# src/jusbrasil_playwright.py
"""
Jusbrasil — busca automatizada via Playwright.

Porta fiel do script jusbrasil_cpf_finder.py para uso dentro da interface gráfica.
Fluxo idêntico:
    nome + UF + faixa etária + máscara de CPF
      → generate_candidates()
      → Playwright (perfil persistente + stealth + delays aleatórios)
      → extract_cpf_fragments() em cada detalhe
      → cpf_matches() contra os candidatos
      → CPFs completos compatíveis

Diferenças em relação ao script CLI:
  - ``uf`` e ``idade`` são opcionais (None = "Todas"/"Qualquer idade"); nesse caso
    os parâmetros correspondentes NÃO entram na URL (o Jusbrasil aplica o default).
  - ``on_log`` e ``on_progress`` permitem integrar com a UI (Tkinter) sem poluir stdout.
  - ``stop_event`` permite cancelar a busca no meio (threading.Event).
  - Retorna um ``JusbrasilResult`` (não apenas a lista de CPFs).

Requisitos:
    pip install playwright beautifulsoup4 playwright-stealth
    playwright install chromium
"""
from __future__ import annotations

import asyncio
import itertools
import json
import random
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

# ── imports opcionais (falham de forma amigável) ────────────────────────────
try:
    from bs4 import BeautifulSoup  # type: ignore
except ImportError:
    BeautifulSoup = None  # type: ignore

_PLAYWRIGHT_OK = True
try:
    from playwright.async_api import async_playwright, Page  # type: ignore
except ImportError:
    _PLAYWRIGHT_OK = False
    async_playwright = None  # type: ignore
    Page = None  # type: ignore

# ── playwright-stealth (v2 preferido, fallback v1) — idêntico ao script ─────
_STEALTH_MODE: Optional[str] = None
try:
    from playwright_stealth import Stealth as _StealthV2  # type: ignore
    _STEALTH_MODE = "v2"
except ImportError:
    try:
        from playwright_stealth import stealth_async as _stealth_v1  # type: ignore
        _STEALTH_MODE = "v1"
    except ImportError:
        _STEALTH_MODE = None


async def _apply_stealth(page: "Page") -> str:
    if _STEALTH_MODE is None:
        return "none"
    try:
        if _STEALTH_MODE == "v2":
            await _StealthV2().apply_stealth_async(page)
        else:
            await _stealth_v1(page)
        return _STEALTH_MODE
    except Exception as e:
        print(f"[!] stealth falhou: {type(e).__name__}: {e}")
        return "none"


# ══════════════════════════════════════════════════════════════════════════════
# Configuração — idêntica ao script
# ══════════════════════════════════════════════════════════════════════════════

BASE_URL    = "https://www.jusbrasil.com.br"
SEARCH_PATH = "/consulta-processual/busca"

AGE_RANGES = ("ate_24", "entre_25_e_44", "entre_45_e_64", "acima_de_64")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

PROFILE_DIR = ".jusbrasil_profile"


# ══════════════════════════════════════════════════════════════════════════════
# CPF — geração, formatação, comparação (idêntico)
# ══════════════════════════════════════════════════════════════════════════════

def _calc_digit(partial: str, weight: int) -> int:
    total = sum(int(d) * w for d, w in zip(partial, range(weight, 1, -1)))
    rest = (total * 10) % 11
    return 0 if rest == 10 else rest


def _build_cpf(base9: str) -> Optional[str]:
    if len(base9) != 9 or len(set(base9)) == 1:
        return None
    d1 = _calc_digit(base9, 10)
    d2 = _calc_digit(base9 + str(d1), 11)
    return base9 + str(d1) + str(d2)


def fmt_cpf(cpf: str) -> str:
    return f"{cpf[:3]}.{cpf[3:6]}.{cpf[6:9]}-{cpf[9:]}"


def generate_candidates(mask: str) -> list[str]:
    clean = re.sub(r"[^0-9Xx*?]", "", mask).upper()
    clean = clean.replace("*", "X").replace("?", "X")
    if len(clean) != 11:
        raise ValueError(f"Máscara inválida: {mask!r} (esperado 11 posições)")
    prefix, suffix = clean[:9], clean[9:]
    x_positions = [i for i, c in enumerate(prefix) if c == "X"]
    out: list[str] = []
    for combo in itertools.product(range(10), repeat=len(x_positions)):
        base = list(prefix)
        for pos, d in zip(x_positions, combo):
            base[pos] = str(d)
        full = _build_cpf("".join(base))
        if not full:
            continue
        if suffix[0] != "X" and full[9] != suffix[0]:
            continue
        if suffix[1] != "X" and full[10] != suffix[1]:
            continue
        out.append(full)
    return out


def cpf_matches(candidate: str, observed: str) -> bool:
    if len(candidate) != 11 or len(observed) != 11:
        return False
    return all(o == "*" or c == o for c, o in zip(candidate, observed))


# ══════════════════════════════════════════════════════════════════════════════
# Nome — normalização, slug, comparação (idêntico)
# ══════════════════════════════════════════════════════════════════════════════

def normalize_name(name: str) -> str:
    name = unicodedata.normalize("NFD", name)
    name = "".join(c for c in name if unicodedata.category(c) != "Mn")
    return " ".join(name.lower().split())


def slugify_name(name: str) -> str:
    n = unicodedata.normalize("NFD", name)
    n = "".join(c for c in n if unicodedata.category(c) != "Mn")
    n = n.lower()
    n = re.sub(r"[^a-z0-9]+", "-", n).strip("-")
    return n


def name_matches(query: str, observed: str, threshold: float = 0.7) -> bool:
    q = normalize_name(query)
    o = normalize_name(observed)
    if not q or not o:
        return False
    if q in o or o in q:
        return True
    qt, ot = set(q.split()), set(o.split())
    return len(qt & ot) / max(1, len(qt | ot)) >= threshold


# ══════════════════════════════════════════════════════════════════════════════
# CPF — extração de texto livre (idêntico)
# ══════════════════════════════════════════════════════════════════════════════

_CPF_RE = re.compile(
    r"(?<![\dXx*])([\dXx*]{3}[.\s][\dXx*]{3}[.\s][\dXx*]{3}[-.\s][\dXx*]{2})(?![\dXx*])"
)


def _normalize_cpf_mask(raw: str) -> Optional[str]:
    s = raw.strip().upper().replace("X", "*").replace("?", "*")
    s = re.sub(r"[^\d*]", "", s)
    return s if len(s) == 11 else None


def extract_cpf_fragments(text: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in _CPF_RE.finditer(text):
        norm = _normalize_cpf_mask(m.group(1))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


# ══════════════════════════════════════════════════════════════════════════════
# Modelo
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class SearchHit:
    nome: str = ""
    cpf_partial: Optional[str] = None
    doc_url: Optional[str] = None
    raw: dict = field(default_factory=dict)


@dataclass
class JusbrasilResult:
    cpfs: list[str] = field(default_factory=list)          # formatados: 000.000.000-00
    cpfs_raw: list[str] = field(default_factory=list)      # 11 dígitos
    matched_urls: list[str] = field(default_factory=list)  # URLs onde achou CPF
    total_urls: int = 0
    cancelled: bool = False
    error: Optional[str] = None


# ══════════════════════════════════════════════════════════════════════════════
# Sleep cancelável (substitui asyncio.sleep quando há stop_event)
# ══════════════════════════════════════════════════════════════════════════════

async def _sleep_cancellable(delay: float, stop_event: Optional[threading.Event]) -> bool:
    """Aguarda `delay` segundos. Retorna False se foi cancelado."""
    if stop_event is None:
        await asyncio.sleep(delay)
        return True
    remaining = delay
    while remaining > 0:
        if stop_event.is_set():
            return False
        step = min(0.5, remaining)
        await asyncio.sleep(step)
        remaining -= step
    return not stop_event.is_set()


# ══════════════════════════════════════════════════════════════════════════════
# Cliente Playwright — mesma lógica do script, com logger injetável
# ══════════════════════════════════════════════════════════════════════════════

class JusbrasilClient:
    def __init__(
        self,
        page: "Page",
        wait_captcha: int = 180,
        log: Callable[[str], None] = print,
        stop_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
    ):
        self.page = page
        self.wait_captcha = wait_captcha
        self.log = log
        self.stop_event = stop_event
        self.on_progress = on_progress

    def _emit(self, **kwargs) -> None:
        if self.on_progress:
            try:
                self.on_progress(kwargs)
            except Exception:
                pass

    @staticmethod
    def _get_page_props(data: dict) -> dict:
        if not isinstance(data, dict):
            return {}
        props = data.get("props")
        if isinstance(props, dict) and isinstance(props.get("pageProps"), dict):
            return props["pageProps"]
        if isinstance(data.get("pageProps"), dict):
            return data["pageProps"]
        return {}

    async def _page_state(self) -> dict:
        try:
            return await self.page.evaluate(
                """() => ({
                    title: document.title || '',
                    has_next_data: !!document.getElementById('__NEXT_DATA__'),
                })"""
            )
        except Exception:
            return {"title": "", "has_next_data": False}

    @staticmethod
    def _is_challenge_title(title: str) -> bool:
        tl = title.lower()
        return (
            "just a moment" in tl or "um momento" in tl
            or "attention required" in tl or "atencao necessaria" in tl
        )

    async def _wait_until_ready(self) -> bool:
        self.log("[*] Aguardando carregar (resolva o captcha na janela, se aparecer)...")
        last_msg = -10
        for i in range(self.wait_captcha):
            if self.stop_event and self.stop_event.is_set():
                return False
            state = await self._page_state()
            title = (state.get("title") or "").strip()
            has_nd = bool(state.get("has_next_data"))
            is_challenge = self._is_challenge_title(title)
            if has_nd and not is_challenge:
                self.log(f"    ✓ página pronta (título: {title[:60]!r})")
                return True
            if i - last_msg >= 5:
                last_msg = i
                if is_challenge:
                    self.log(f"    ⏳ captcha visível (título: {title[:50]!r}, {i}s)")
                elif not has_nd:
                    self.log(f"    ⏳ carregando… (título: {title[:50]!r}, {i}s)")
            await asyncio.sleep(1)
        return False

    async def _extract_next_data(self) -> Optional[dict]:
        try:
            data = await self.page.evaluate(
                """() => {
                    const el = document.getElementById('__NEXT_DATA__');
                    if (!el) return null;
                    try { return JSON.parse(el.textContent); } catch(e) { return null; }
                }"""
            )
            if data:
                return data
        except Exception:
            pass
        try:
            html = await self.page.content()
        except Exception:
            return None
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
        if not m:
            return None
        try:
            return json.loads(m.group(1))
        except Exception:
            return None

    async def _extract_urls_from_dom(self, slug: str = "") -> list[str]:
        try:
            urls = await self.page.evaluate(
                """([slug]) => {
                    const seen = new Set();
                    const out = [];
                    document.querySelectorAll('a[href*="/nome/"]').forEach(a => {
                        const h = a.href;
                        if (!h || seen.has(h)) return;
                        if (!h.includes('/cpf-')) return;
                        if (slug && !h.includes('/nome/' + slug + '/')) return;
                        seen.add(h);
                        out.push(h);
                    });
                    return out;
                }""",
                [slug],
            )
            return urls or []
        except Exception as e:
            self.log(f"[!] _extract_urls_from_dom: {e}")
            return []

    def _parse_search(self, data: dict) -> list[SearchHit]:
        page_props = self._get_page_props(data)
        hits: list[SearchHit] = []
        seen_doc: set[str] = set()

        apollo = page_props.get("__APOLLO_STATE__") or {}

        def walk(obj, depth=0):
            if depth > 15:
                return
            if isinstance(obj, dict):
                fields = obj.get("fields")
                if isinstance(fields, dict) and "identification_number" in fields:
                    nome = (
                        fields.get("display_name")
                        or fields.get("identification_name")
                        or ""
                    )
                    ident = fields.get("identification_number", "") or ""
                    cpf = _normalize_cpf_mask(ident) if ident else None
                    if cpf and not any(c.isdigit() for c in cpf):
                        cpf = None
                    doc = fields.get("url")
                    if doc and not doc.startswith("http"):
                        doc = BASE_URL + doc
                    if doc and doc not in seen_doc:
                        seen_doc.add(doc)
                        hits.append(SearchHit(
                            nome=nome, cpf_partial=cpf, doc_url=doc, raw=fields,
                        ))
                    return
                for v in obj.values():
                    walk(v, depth + 1)
            elif isinstance(obj, list):
                for v in obj:
                    walk(v, depth + 1)

        walk(apollo)

        if not hits:
            metadata = page_props.get("metadata") or {}
            for r in metadata.get("seoResults") or []:
                if isinstance(r, dict):
                    doc = r.get("docUrl") or r.get("url")
                    if doc and not doc.startswith("http"):
                        doc = BASE_URL + doc
                    if doc and doc not in seen_doc:
                        seen_doc.add(doc)
                        title = r.get("title", "") or ""
                        nome = re.sub(r"<[^>]+>", "", title).strip()
                        hits.append(SearchHit(nome=nome, doc_url=doc, raw=r))

        return hits

    async def _click_next(self) -> bool:
        selectors = [
            'a[aria-label*="próxima página" i]',
            'a[aria-label*="proxima pagina" i]',
            'a[aria-label*="róxim" i]',
            'a[aria-label*="next" i]',
            'button[aria-label*="róxim" i]',
            'button[aria-label*="next" i]',
            'a[rel="next"]',
            'a:has-text("Próxima")',
            'a:has-text("Next")',
        ]
        for sel in selectors:
            try:
                elements = await self.page.query_selector_all(sel)
            except Exception:
                continue
            for el in elements:
                try:
                    if not await el.is_visible():
                        continue
                    if not await el.is_enabled():
                        continue
                    aria_disabled = await el.get_attribute("aria-disabled")
                    if aria_disabled == "true":
                        continue
                    cls = ((await el.get_attribute("class")) or "").lower()
                    if "disabled" in cls:
                        continue
                    await el.click(timeout=5000)
                    self.log(f"    ✓ clicou: {sel}")
                    return True
                except Exception:
                    continue
        return False

    async def _try_param_pagination(
        self, json_url: str, base_params: dict, page_num: int
    ) -> Optional[dict]:
        self.log("    [fallback] tentando JSON com params alternativos…")
        for name, value in [
            ("p", page_num),
            ("pagina", page_num),
            ("page", page_num),
            ("pag", page_num),
            ("offset", (page_num - 1) * 10),
        ]:
            try:
                result = await self.page.evaluate(
                    """async ([url, params]) => {
                        const qs = new URLSearchParams(params).toString();
                        const r = await fetch(url + '?' + qs, {credentials: 'include'});
                        if (!r.ok) return null;
                        try { return await r.json(); } catch(e) { return null; }
                    }""",
                    [json_url, {**base_params, name: value}],
                )
            except Exception:
                result = None
            if not result:
                continue
            current = (self._get_page_props(result).get("metadata") or {}).get("currentPage") or 0
            if current == page_num:
                self.log(f"    ✓ '{name}={value}' funcionou (currentPage={current})")
                return result
        return None

    async def search(
        self,
        nome: str,
        uf: Optional[str] = None,
        idade: Optional[str] = None,
        max_pages: int = 10,
        pagination_delay: tuple[float, float] = (1.0, 3.0),
    ) -> list[SearchHit]:
        slug = slugify_name(nome)

        # ── URL inicial: só inclui uf/faixaEtaria quando o valor foi informado ──
        params: dict[str, str] = {"q": quote(nome)}
        if uf:
            params["uf"] = quote(uf)
        if idade:
            params["faixaEtaria"] = quote(idade)
        initial_url = f"{BASE_URL}{SEARCH_PATH}?" + "&".join(f"{k}={v}" for k, v in params.items())

        self.log(f"[*] Abrindo página inicial: {initial_url}")
        try:
            await self.page.goto(initial_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            self.log(f"[!] goto inicial: {e}")

        if not await self._wait_until_ready():
            self.log("[!] Página não ficou pronta no tempo esperado.")
            return []

        initial = await self._extract_next_data()
        if not initial:
            self.log("[!] __NEXT_DATA__ indisponível.")
            return []

        build_id = initial.get("buildId") or ""
        total_results = (self._get_page_props(initial).get("metadata") or {}).get("resultCount", 0)
        n_pages = max(1, min(max_pages, (total_results + 9) // 10))
        self.log(f"[*] buildId: {build_id or '(vazio)'}")
        self.log(f"[*] Total: {total_results} → {n_pages} página(s)")
        self.log(f"[*] Slug: {slug!r}")

        self._emit(stage="search", page=1, total_pages=n_pages, total_results=total_results)

        all_urls: list[str] = []
        seen: set[str] = set()

        for h in self._parse_search(initial):
            if h.doc_url and h.doc_url not in seen:
                seen.add(h.doc_url)
                all_urls.append(h.doc_url)
        for u in await self._extract_urls_from_dom(slug):
            if u not in seen:
                seen.add(u)
                all_urls.append(u)
        self.log(f"    → {len(all_urls)} URLs na página 1")

        json_url = (
            f"{BASE_URL}/_next/data/{build_id}/pt-BR/consulta-processual/busca.json"
            if build_id else ""
        )
        # ── Parâmetros para a paginação via JSON: idem, só inclui o que foi informado ──
        base_params: dict[str, str] = {"q": nome}
        if uf:
            base_params["uf"] = uf
        if idade:
            base_params["faixaEtaria"] = idade

        for page_num in range(2, n_pages + 1):
            if self.stop_event and self.stop_event.is_set():
                self.log("[!] Cancelado pelo usuário.")
                break

            d = random.uniform(*pagination_delay)
            self.log(f"[*] Página {page_num}/{n_pages}  (⏱ aguardando {d:.1f}s)")
            if not await _sleep_cancellable(d, self.stop_event):
                self.log("[!] Cancelado pelo usuário.")
                break

            self._emit(stage="search", page=page_num, total_pages=n_pages)

            page_urls: list[str] = []

            clicked = await self._click_next()
            if clicked:
                await asyncio.sleep(2.0)
                try:
                    await self.page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
                await asyncio.sleep(1.0)
                page_urls = await self._extract_urls_from_dom(slug)

            if not page_urls and json_url:
                data = await self._try_param_pagination(json_url, base_params, page_num)
                if data:
                    page_urls = [
                        h.doc_url for h in self._parse_search(data) if h.doc_url
                    ]

            new_count = 0
            for u in page_urls:
                if u and u not in seen:
                    seen.add(u)
                    all_urls.append(u)
                    new_count += 1
            self.log(f"    → {new_count} novas URLs (total: {len(all_urls)})")

            if new_count == 0:
                self.log("    ⚠ sem URLs novas — encerrando paginação")
                break

        self.log(f"[*] Total final de URLs únicas: {len(all_urls)}")
        return [SearchHit(doc_url=u, raw={"source": "aggregated"}) for u in all_urls]

    async def fetch_detail(self, doc_url: str) -> tuple[Optional[str], Optional[str]]:
        try:
            await self.page.goto(doc_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            self.log(f"[!] goto detail falhou: {e}")

        for i in range(self.wait_captcha):
            if self.stop_event and self.stop_event.is_set():
                return None, None
            state = await self._page_state()
            title = (state.get("title") or "").strip()
            has_nd = bool(state.get("has_next_data"))
            if has_nd and not self._is_challenge_title(title):
                break
            if i > 0 and i % 10 == 0:
                self.log(f"      ⏳ captcha na página de detalhe (título: {title[:40]!r}, {i}s) — resolva na janela")
            await asyncio.sleep(1)
        else:
            self.log("      ⚠ tempo esgotado no captcha do detalhe")
            return None, None

        try:
            await self.page.wait_for_function(
                """() => /\*{2,}[\d.*\-\s]+/.test(document.body.innerText)""",
                timeout=15000,
            )
        except Exception:
            pass
        await asyncio.sleep(1.0)

        html = await self.page.content()

        soup = BeautifulSoup(html, "html.parser")
        for t in soup(["script", "style", "noscript"]):
            t.decompose()
        text = soup.get_text(" ")

        frags = [f for f in extract_cpf_fragments(text) if any(c.isdigit() for c in f)]
        if not frags:
            return None, None
        frags.sort(key=lambda f: f.count("*"))
        return frags[0], None


# ══════════════════════════════════════════════════════════════════════════════
# Orquestração (mesma do script, adaptada para GUI)
# ══════════════════════════════════════════════════════════════════════════════

async def run_search(
    nome: str,
    cpf_mask: str,
    uf: Optional[str] = None,
    idade: Optional[str] = None,
    headless: bool = True,
    wait_captcha: int = 180,
    profile_dir: str = PROFILE_DIR,
    min_delay: float = 3.0,
    max_delay: float = 10.0,
    no_stealth: bool = False,
    on_log: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[dict], None]] = None,
    stop_event: Optional[threading.Event] = None,
) -> JusbrasilResult:
    """Executa a busca exatamente como o script CLI. Retorna JusbrasilResult.

    Args:
        nome: nome completo a pesquisar (obrigatório; a busca do Jusbrasil é por ``q=nome``).
        cpf_mask: máscara de CPF com X (ex.: ``XXX.768.156-XX``); deve ter 11 posições.
        uf: UF (ex.: ``"SP"``). ``None`` = sem filtro.
        idade: valor de ``faixaEtaria`` (ex.: ``"entre_25_e_44"``). ``None`` = sem filtro.
        headless: ``False`` abre a janela do Chromium (necessário p/ resolver captcha).
        wait_captcha: segundos máximos de espera em cada tela de captcha.
        profile_dir: diretório do perfil persistente (cookies).
        min_delay, max_delay: intervalo aleatório entre detalhes.
        no_stealth: desativa playwright-stealth (diagnóstico).
        on_log: callback de log (chamado com texto).
        on_progress: callback de progresso (dict com ``stage`` e campos específicos).
        stop_event: evento para cancelar a busca no meio.
    """
    result = JusbrasilResult()

    if not _PLAYWRIGHT_OK:
        result.error = "playwright não instalado. Rode: pip install playwright && playwright install chromium"
        return result
    if BeautifulSoup is None:
        result.error = "beautifulsoup4 não instalado. Rode: pip install beautifulsoup4"
        return result

    def log(msg: str) -> None:
        try:
            print(msg)
        except Exception:
            pass
        if on_log:
            try:
                on_log(msg)
            except Exception:
                pass

    def emit(**kwargs) -> None:
        if on_progress:
            try:
                on_progress(kwargs)
            except Exception:
                pass

    nome = " ".join(nome.split())
    log(f"[*] Nome normalizado: {nome!r}")

    try:
        candidates = generate_candidates(cpf_mask)
    except ValueError as e:
        result.error = str(e)
        log(f"[!] {e}")
        return result

    log(f"[*] Candidatos gerados: {len(candidates)}")

    if min_delay < 0 or max_delay < min_delay:
        log(f"[!] Par de delays inválido ({min_delay}, {max_delay}) — usando padrão (3, 10)")
        min_delay, max_delay = 3.0, 10.0
    log(f"[*] Delay entre detalhes: {min_delay:.1f}s–{max_delay:.1f}s (aleatório)")

    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    if not any(Path(profile_dir).iterdir()):
        log(f"[i] Criando perfil em {profile_dir}/ (vai pedir captcha a 1ª vez)")

    context = None
    try:
        async with async_playwright() as p:
            launch_kwargs = dict(
                user_data_dir=profile_dir,
                headless=headless,
                locale="pt-BR",
                user_agent=_UA,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-features=IsolateOrigins,site-per-process",
                ],
            )
            try:
                context = await p.chromium.launch_persistent_context(
                    channel="chrome", **launch_kwargs
                )
                log("[i] Usando Chrome instalado")
            except Exception:
                context = await p.chromium.launch_persistent_context(**launch_kwargs)
                log("[i] Usando Chromium do Playwright")

            page = context.pages[0] if context.pages else await context.new_page()

            if no_stealth:
                log("[i] Stealth desativado")
            else:
                mode = await _apply_stealth(page)
                if mode == "none":
                    log("[i] playwright-stealth não instalado — pip install playwright-stealth")
                else:
                    log(f"[i] Stealth aplicado (playwright-stealth {mode})")

            client = JusbrasilClient(
                page,
                wait_captcha=wait_captcha,
                log=log,
                stop_event=stop_event,
                on_progress=on_progress,
            )

            log(f"[*] Buscando: nome={nome!r} uf={uf or '(todas)'} idade={idade or '(qualquer)'}")
            hits = await client.search(
                nome, uf=uf, idade=idade,
                pagination_delay=(max(1.0, min_delay * 0.3), max(2.0, max_delay * 0.4)),
            )
            result.total_urls = len(hits)
            log(f"[*] Total de URLs coletadas: {len(hits)}")

            if not hits:
                return result

            final_matches: dict[str, bool] = {}
            fetched = 0
            total_hits = len(hits)

            emit(stage="detail_start", total=total_hits)

            for idx, hit in enumerate(hits, 1):
                if stop_event and stop_event.is_set():
                    result.cancelled = True
                    log("[!] Cancelado pelo usuário.")
                    break

                if hit.nome and not name_matches(nome, hit.nome):
                    continue
                if hit.cpf_partial and not any(
                    cpf_matches(c, hit.cpf_partial) for c in candidates
                ):
                    continue
                if not hit.doc_url:
                    continue

                if fetched > 0:
                    delay = random.uniform(min_delay, max_delay)
                    log(f"      ⏱  aguardando {delay:.1f}s…")
                    if not await _sleep_cancellable(delay, stop_event):
                        result.cancelled = True
                        log("[!] Cancelado pelo usuário.")
                        break

                log(f"[{idx:03d}/{total_hits}] Abrindo {hit.doc_url}")
                emit(stage="detail", current=idx, total=total_hits, url=hit.doc_url)

                detail_cpf, _ = await client.fetch_detail(hit.doc_url)
                fetched += 1

                if detail_cpf:
                    compat = [c for c in candidates if cpf_matches(c, detail_cpf)]
                    log(f"      → CPF: {detail_cpf} | compatíveis: {len(compat)}")
                    for c in compat:
                        if c not in final_matches:
                            final_matches[c] = True
                            result.cpfs_raw.append(c)
                            result.cpfs.append(fmt_cpf(c))
                            if hit.doc_url:
                                result.matched_urls.append(hit.doc_url)
                            emit(stage="cpf_found", cpf=fmt_cpf(c), url=hit.doc_url)
                else:
                    log("      → sem CPF visível")

            result.cpfs_raw = sorted(set(result.cpfs_raw))
            result.cpfs = [fmt_cpf(c) for c in result.cpfs_raw]

    except Exception as e:
        result.error = f"{type(e).__name__}: {e}"
        log(f"[ERRO] {result.error}")
    finally:
        try:
            if context is not None:
                await context.close()
        except Exception:
            pass

    return result
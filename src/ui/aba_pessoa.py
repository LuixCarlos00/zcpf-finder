"""Aba "Busca de pessoa": CPF/máscara + nome, com a fonte escolhida na própria tela.

Junta a antiga "Busca de CPF" e a "Busca por Nome" numa tela só:
  - Portal da Transparência → máscara → candidatos → Portal (cpf_finder);
  - Jusbrasil → Playwright automatizado (nome + máscara + UF + faixa etária),
    exatamente como o script CLI jusbrasil_cpf_finder.py.
"""

from __future__ import annotations

import asyncio
import csv
import queue
import re
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import aiohttp

from jusbrasil_playwright import run_search, JusbrasilResult, AGE_RANGES
from caminhos import pasta_resultados
from cpf_finder import _API_HEADERS, fmt, generate_candidates, names_match, query_term_status
from jusbrasil import url_busca_pessoa
from ui.tema import Tema, icone_dica
from ui.widgets import AreaLog, Tabela, adicionar_cartao, formatar_numero

FONTE_PORTAL = "portal"
FONTE_JUSBRASIL = "jusbrasil"
DICA_FONTE = (
    "Portal da Transparência: aceita CPF completo, meio do CPF ou máscara com X; gera os candidatos "
    "e consulta cada um. O nome (opcional) separa confirmados e divergentes.\n\n"
    "Jusbrasil: executa o script jusbrasil_cpf_finder.py via Playwright, com nome + máscara + UF "
    "+ faixa etária. O navegador abre automaticamente; na 1ª vez pode ser preciso resolver o "
    "captcha na janela. O perfil persistente guarda os cookies para as próximas execuções."
)

INTERVALO_FILA_MS = 100
# Acima disso a busca leva muito tempo e gera muita requisição: pedimos confirmação.
LIMITE_CONFIRMACAO = 100_000

COLUNAS = (
    ("cpf", "CPF", 140, False),
    ("nome", "Nome", 300, True),
    ("cpf_parcial", "CPF (portal)", 150, False),
    ("skPessoa", "skPessoa", 110, False),
    ("relacao", "Relação GF", 240, True),
)
DICA_WORKERS = (
    "Quantos CPFs são consultados no Portal ao mesmo tempo (1 a 50).\n\n"
    "Mais requisições = busca mais rápida, porém o Portal pode limitar ou bloquear "
    "temporariamente o acesso. Se aparecerem muitos erros ou nenhum resultado, reduza o valor."
)
DICA_MATCH_FROUXO = (
    "Define o quanto o nome informado precisa bater com o nome do Portal.\n\n"
    "Desmarcado (estrito): todas as palavras do nome digitado precisam aparecer no nome do Portal "
    "(ignorando acentos e variações como Z/S, PH/F, Y/I).\n\n"
    "Marcado (frouxo): aceita também 2 palavras em comum ou nomes muito parecidos. "
    "Encontra mais pessoas, mas gera falsos positivos."
)
DICA_SSL = (
    "Desliga a verificação do certificado de segurança (HTTPS) do Portal.\n\n"
    "Use só se a busca falhar com erro de certificado, comum em redes corporativas com proxy."
)

UFS = ("AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA",
       "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO")
UF_TODAS = "Todas"
# Faixa etária do Jusbrasil: rótulo amigável → valor do parâmetro ``faixaEtaria`` da URL.
FAIXAS_ETARIAS: dict[str, str | None] = {
    "Qualquer idade": None,
    "Até 24 anos": "ate_24",
    "Entre 25 e 44 anos": "entre_25_e_44",
    "Entre 45 e 64 anos": "entre_45_e_64",
    "65 anos ou mais": "acima_de_64",
}
DICA_FILTROS_JUS = (
    "Filtros da busca no Jusbrasil.\n\n"
    "UF e faixa etária são repassadas ao script exatamente como o site espera "
    "(parâmetros ``uf`` e ``faixaEtaria``). Com CPF completo, o Jusbrasil ignora UF/faixa, "
    "porque o CPF já é exato."
)


def descrever_entrada(raw: str) -> tuple[str, int] | None:
    """Prevê, sem gerar a lista, como a entrada será interpretada.

    Espelha as regras de ``cpf_finder.generate_candidates`` só para exibir uma
    prévia barata a cada tecla (gerar a lista de verdade pode custar bilhões de itens).

    Args:
        raw (str): texto digitado pelo usuário.

    Returns:
        tuple[str, int] | None: (máscara ``XXX.XXX.XXX-XX``, estimativa de candidatos),
        ou None se a entrada estiver vazia ou inválida.
    """
    limpo = re.sub(r"[^0-9Xx]", "", raw).upper()
    if not limpo or len(limpo) > 11:
        return None
    if len(limpo) == 11 and "X" not in limpo:
        mascara = limpo
    elif "X" not in limpo and len(limpo) == 6:
        mascara = "XXX" + limpo + "XX"
    else:
        mascara = limpo.ljust(11, "X")
    total = 10 ** mascara[:9].count("X")
    return f"{mascara[:3]}.{mascara[3:6]}.{mascara[6:9]}-{mascara[9:]}", total


class AbaPessoa(ttk.Frame):
    """Busca de pessoa por CPF/máscara e nome, com escolha da fonte: Portal ou Jusbrasil."""

    def __init__(self, pai: tk.Widget, tema: Tema):
        super().__init__(pai, padding=(0, 12, 0, 0))
        self.tema = tema
        self.queue: queue.Queue = queue.Queue()
        self.confirmados: list[dict] = []
        self.divergentes: list[dict] = []
        self.searching = False
        self._cancelar = threading.Event()
        self._inicio = 0.0
        self._falhas = 0
        self._jusbrasil_stop: threading.Event | None = None
        self._jusbrasil_thread: threading.Thread | None = None

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self._montar_busca()
        self._montar_resultados()
        self._montar_rodape()
        self._atualizar_previa()
        self._poll_queue()

    # ── Construção ─────────────────────────────────────────────────────────
    def _montar_busca(self):
        cartao = ttk.Frame(self, style="Painel.TFrame", padding=18)
        cartao.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        cartao.columnconfigure(0, weight=3)
        cartao.columnconfigure(1, weight=2)

        ttk.Label(cartao, text="CPF, meio ou máscara", style="Secao.TLabel").grid(row=0, column=0, sticky="w")
        self.var_cpf = tk.StringVar()
        self.var_cpf.trace_add("write", lambda *_: self._atualizar_previa())
        self.entry_cpf = ttk.Entry(cartao, textvariable=self.var_cpf)
        self.entry_cpf.grid(row=1, column=0, sticky="ew", pady=(6, 0), padx=(0, 14))
        self.lbl_previa = ttk.Label(cartao, style="Previa.TLabel")
        self.lbl_previa.grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Label(cartao, style="Dica.TLabel",
                  text="Ex.: 12345678909  ·  456.789 (meio → XXX.456.789-XX)  ·  XXX.456.789.XX",
                  ).grid(row=3, column=0, sticky="w", pady=(2, 0))

        ttk.Label(cartao, text="Nome (opcional)", style="Secao.TLabel").grid(row=0, column=1, sticky="w")
        self.entry_nome = ttk.Entry(cartao)
        self.entry_nome.grid(row=1, column=1, sticky="ew", pady=(6, 0))
        ttk.Label(cartao, style="Dica.TLabel", wraplength=360, justify=tk.LEFT,
                  text="Com nome, os registros são separados em confirmados e divergentes. "
                       "No Jusbrasil (Playwright), o nome é obrigatório: a busca é feita por ele "
                       "e o CPF/máscara filtra os resultados.",
                  ).grid(row=2, column=1, rowspan=2, sticky="nw", pady=(6, 0))

        ttk.Separator(cartao).grid(row=4, column=0, columnspan=2, sticky="ew", pady=14)

        fonte = ttk.Frame(cartao, style="Painel.TFrame")
        fonte.grid(row=5, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(fonte, text="Buscar em", style="Secao.TLabel").pack(side=tk.LEFT, padx=(0, 12))
        self.var_fonte = tk.StringVar(value=FONTE_PORTAL)
        self.var_fonte.trace_add("write", lambda *_: self._ao_trocar_fonte())
        self.radios_fonte = [
            ttk.Radiobutton(fonte, text=rotulo, value=valor, variable=self.var_fonte, style="Painel.TRadiobutton")
            for valor, rotulo in ((FONTE_PORTAL, "Portal da Transparência"), (FONTE_JUSBRASIL, "Jusbrasil"))
        ]
        for radio in self.radios_fonte:
            radio.pack(side=tk.LEFT, padx=(0, 16))
        icone_dica(fonte, DICA_FONTE, self.tema).pack(side=tk.LEFT)

        linha = ttk.Frame(cartao, style="Painel.TFrame")
        linha.grid(row=6, column=0, columnspan=2, sticky="ew")
        linha.columnconfigure(3, weight=1)

        opt_workers = ttk.Frame(linha, style="Painel.TFrame")
        opt_workers.grid(row=0, column=0, sticky="w", padx=(0, 20))
        ttk.Label(opt_workers, text="Requisições simultâneas", style="Painel.TLabel").pack(side=tk.LEFT)
        icone_dica(opt_workers, DICA_WORKERS, self.tema).pack(side=tk.LEFT, padx=(4, 8))
        self.spin_workers = ttk.Spinbox(opt_workers, from_=1, to=50, width=5)
        self.spin_workers.set(20)
        self.spin_workers.pack(side=tk.LEFT)

        self.var_loose = tk.BooleanVar(value=False)
        self.chk_loose = self._opcao(linha, 1, "Match frouxo de nome", self.var_loose, DICA_MATCH_FROUXO)
        self.var_insecure = tk.BooleanVar(value=False)
        self.chk_insecure = self._opcao(linha, 2, "Ignorar SSL", self.var_insecure, DICA_SSL)

        self.btn_limpar = ttk.Button(linha, text="Limpar", command=self._on_clear)
        self.btn_limpar.grid(row=0, column=4, sticky="e", padx=(0, 8))
        self.btn_buscar = ttk.Button(linha, text="Buscar", command=self._on_search, style="Destaque.TButton")
        self.btn_buscar.grid(row=0, column=5, sticky="e")

        # Filtros do Jusbrasil (UF + faixa etária + mostrar navegador).
        self.filtros_jus = ttk.Frame(cartao, style="Painel.TFrame")
        self.filtros_jus.grid(row=7, column=0, columnspan=2, sticky="w", pady=(12, 0))
        ttk.Label(self.filtros_jus, text="Filtros do Jusbrasil:", style="Painel.TLabel").pack(side=tk.LEFT)
        icone_dica(self.filtros_jus, DICA_FILTROS_JUS, self.tema).pack(side=tk.LEFT, padx=(4, 14))
        ttk.Label(self.filtros_jus, text="UF", style="Painel.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        self.cmb_uf = ttk.Combobox(self.filtros_jus, values=(UF_TODAS, *UFS), state="readonly", width=7)
        self.cmb_uf.set(UF_TODAS)
        self.cmb_uf.pack(side=tk.LEFT, padx=(0, 16))
        ttk.Label(self.filtros_jus, text="Faixa etária", style="Painel.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        self.cmb_faixa = ttk.Combobox(self.filtros_jus, values=list(FAIXAS_ETARIAS), state="readonly", width=18)
        self.cmb_faixa.set(next(iter(FAIXAS_ETARIAS)))
        self.cmb_faixa.pack(side=tk.LEFT)

        self.var_mostrar_navegador = tk.BooleanVar(value=True)
        self.chk_mostrar_navegador = ttk.Checkbutton(
            self.filtros_jus, text="Mostrar navegador (resolver captcha)",
            variable=self.var_mostrar_navegador, style="Painel.TCheckbutton",
        )
        self.chk_mostrar_navegador.pack(side=tk.LEFT, padx=(20, 0))

        self.filtros_jus.grid_remove()

        for entry in (self.entry_cpf, self.entry_nome):
            entry.bind("<Return>", lambda _e: self._on_search())
        self._controles_portal = [self.spin_workers, self.chk_loose, self.chk_insecure]
        self._controles_busca = [self.entry_cpf, self.entry_nome, *self.radios_fonte,
                                 *self._controles_portal, self.btn_limpar]

    def _ao_trocar_fonte(self):
        portal = self.var_fonte.get() == FONTE_PORTAL
        for w in self._controles_portal:
            w.configure(state="normal" if portal else "disabled")
        if portal:
            self.filtros_jus.grid_remove()
        else:
            self.filtros_jus.grid()
        self.btn_buscar.configure(text="Buscar" if portal else "Buscar no Jusbrasil")
        self._atualizar_previa()

    def _filtros_jusbrasil(self) -> tuple[str | None, str | None]:
        uf = self.cmb_uf.get()
        uf = None if uf in ("", UF_TODAS) else uf
        return uf, FAIXAS_ETARIAS.get(self.cmb_faixa.get())

    def _opcao(self, pai, coluna: int, texto: str, var: tk.BooleanVar, dica: str) -> ttk.Checkbutton:
        caixa = ttk.Frame(pai, style="Painel.TFrame")
        caixa.grid(row=0, column=coluna, sticky="w", padx=(0, 20))
        chk = ttk.Checkbutton(caixa, text=texto, variable=var, style="Painel.TCheckbutton")
        chk.pack(side=tk.LEFT)
        icone_dica(caixa, dica, self.tema).pack(side=tk.LEFT, padx=(4, 0))
        return chk

    def _montar_resultados(self):
        area = ttk.Frame(self)
        area.grid(row=1, column=0, sticky="nsew")
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)

        self.notebook = ttk.Notebook(area)
        self.notebook.grid(row=0, column=0, sticky="nsew")
        self.tab_conf = self._aba("Confirmados", lambda p: Tabela(
            p, self.tema, COLUNAS, self._status, coluna_copia="cpf",
            acoes_extras=[("Abrir no Jusbrasil (navegador)", lambda: self._jusbrasil_da_linha(self.tab_conf))]))
        self.tab_div = self._aba("Divergentes", lambda p: Tabela(
            p, self.tema, COLUNAS, self._status, coluna_copia="cpf",
            acoes_extras=[("Abrir no Jusbrasil (navegador)", lambda: self._jusbrasil_da_linha(self.tab_div))]))
        self.log = self._aba("Log", lambda p: AreaLog(p, self.tema))
        self._atualizar_abas()

        barra = ttk.Frame(area, padding=(0, 8, 0, 0))
        barra.grid(row=1, column=0, sticky="ew")
        ttk.Label(barra, style="Subtitulo.TLabel",
                  text="Duplo clique copia  ·  botão direito: mais opções").pack(side=tk.LEFT)
        self.btn_txt = ttk.Button(barra, text="Exportar TXT (completo)", command=self._on_export_txt,
                                  state="disabled")
        self.btn_txt.pack(side=tk.RIGHT)
        self.btn_csv = ttk.Button(barra, text="Exportar CSV (confirmados)", command=self._on_export_csv,
                                  state="disabled")
        self.btn_csv.pack(side=tk.RIGHT, padx=(0, 8))

    def _aba(self, titulo: str, criar):
        return adicionar_cartao(self.notebook, titulo, criar)

    def _montar_rodape(self):
        rodape = ttk.Frame(self, padding=(0, 10, 0, 0))
        rodape.grid(row=2, column=0, sticky="ew")
        rodape.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(rodape, orient=tk.HORIZONTAL, mode="determinate", maximum=1)
        self.progress.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.lbl_status = ttk.Label(rodape, text="Pronto.", style="Subtitulo.TLabel")
        self.lbl_status.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.btn_cancelar = ttk.Button(rodape, text="Cancelar", command=self.cancelar, style="Perigo.TButton")

    # ── Helpers de UI ──────────────────────────────────────────────────────
    def _status(self, texto: str):
        if not self.searching:
            self.lbl_status.configure(text=texto)

    def _atualizar_previa(self):
        texto = self.var_cpf.get().strip()
        if getattr(self, "var_fonte", None) and self.var_fonte.get() == FONTE_JUSBRASIL:
            self._previa_jusbrasil(texto)
            return
        if not texto:
            self.lbl_previa.configure(text="Digite um CPF, o meio dele ou uma máscara com X.", style="Dica.TLabel")
            return
        previa = descrever_entrada(texto)
        if previa is None:
            self.lbl_previa.configure(text="Entrada inválida: use dígitos e X, no máximo 11.",
                                      style="PreviaErro.TLabel")
            return
        mascara, total = previa
        plural = "candidato" if total == 1 else "candidatos"
        estilo = "PreviaAlerta.TLabel" if total > LIMITE_CONFIRMACAO else "Previa.TLabel"
        self.lbl_previa.configure(text=f"{mascara}   ·   até {formatar_numero(total)} {plural}", style=estilo)

    def _atualizar_abas(self):
        self.notebook.tab(0, text=f"Confirmados  ({len(self.confirmados)})")
        self.notebook.tab(1, text=f"Divergentes  ({len(self.divergentes)})")

    def _set_buscando(self, ativo: bool):
        self.searching = ativo
        estado = "disabled" if ativo else "normal"
        for w in self._controles_busca:
            w.configure(state=estado)
        self.btn_buscar.configure(state=estado, text="Buscando…" if ativo else "Buscar")
        if ativo:
            self.btn_csv.configure(state="disabled")
            self.btn_txt.configure(state="disabled")
            self.btn_cancelar.configure(state="normal", text="Cancelar")
            self.btn_cancelar.grid(row=1, column=1, sticky="e", pady=(6, 0))
        else:
            self._ao_trocar_fonte()
            self.btn_cancelar.grid_remove()
            self.btn_csv.configure(state="normal" if self.confirmados else "disabled")
            self.btn_txt.configure(state="normal" if (self.confirmados or self.divergentes) else "disabled")

    def _limpar_resultados(self):
        for tabela in (self.tab_conf, self.tab_div):
            tabela.limpar()
        self.confirmados.clear()
        self.divergentes.clear()
        self._atualizar_abas()
        self.log.limpar()
        self.progress.configure(value=0, maximum=1)
        self.btn_csv.configure(state="disabled")
        self.btn_txt.configure(state="disabled")

    def _on_clear(self):
        if self.searching:
            return
        self.var_cpf.set("")
        self.entry_nome.delete(0, "end")
        self._limpar_resultados()
        self.lbl_status.configure(text="Pronto.")
        self.entry_cpf.focus_set()

    def focar(self):
        self.entry_cpf.focus_set()

    def preencher(self, meio: str, nome: str) -> bool:
        if self.searching:
            self.lbl_status.configure(text="Há uma busca em andamento; aguarde ou cancele antes.")
            return False
        self.var_fonte.set(FONTE_PORTAL)
        self.var_cpf.set(f"{meio[:3]}.{meio[3:]}")
        self.entry_nome.delete(0, "end")
        self.entry_nome.insert(0, nome)
        self.lbl_status.configure(text="Campos preenchidos a partir do sócio. Confira e clique em Buscar.")
        self.btn_buscar.focus_set()
        return True

    # ── Jusbrasil (Playwright) ─────────────────────────────────────────────
    def _previa_jusbrasil(self, texto: str):
        """Agora o Jusbrasil roda via Playwright: qualquer máscara é válida (mas exige nome)."""
        if not texto:
            self.lbl_previa.configure(
                text="Jusbrasil: informe CPF/máscara + nome, ou só o nome para busca por nome.",
                style="Dica.TLabel")
            return
        previa = descrever_entrada(texto)
        if previa is None:
            self.lbl_previa.configure(text="CPF/máscara inválida: use dígitos e X, no máximo 11.",
                                      style="PreviaErro.TLabel")
            return
        mascara, total = previa
        if total == 1:
            self.lbl_previa.configure(
                text=f"{mascara}   ·   busca direta no Jusbrasil (CPF completo)",
                style="Previa.TLabel")
        else:
            plural = "candidato" if total == 1 else "candidatos"
            estilo = "PreviaAlerta.TLabel" if total > LIMITE_CONFIRMACAO else "Previa.TLabel"
            self.lbl_previa.configure(
                text=f"{mascara}   ·   até {formatar_numero(total)} {plural} a testar no Jusbrasil",
                style=estilo)

    def _buscar_jusbrasil(self):
        """Executa a busca Jusbrasil via Playwright (mesmo fluxo do script CLI).

        Fluxo: nome + CPF/máscara + UF + faixa etária.
          - Com CPF: chama ``run_search`` (Playwright + stealth + delays), passando a
            máscara NORMALIZADA (ex.: '456.789' → 'XXX.456.789-XX'). Nome é obrigatório
            porque o script original pesquisa por ``q=nome`` e usa o CPF para filtrar.
          - Sem CPF: abre a busca por nome no navegador do sistema (fallback antigo).
        """
        if self._jusbrasil_thread and self._jusbrasil_thread.is_alive():
            self.log.escrever("Já existe uma busca Jusbrasil em andamento.", "aviso")
            return

        cpf = self.var_cpf.get().strip()
        nome = self.entry_nome.get().strip()
        uf, faixa = self._filtros_jusbrasil()

        # ── Fallback: sem CPF, abre a busca por nome no navegador ──
        if not cpf:
            if not nome:
                messagebox.showerror(
                    "Jusbrasil",
                    "Informe nome + CPF/máscara. Sem CPF, o Jusbrasil é aberto no navegador "
                    "pelo nome.")
                return
            try:
                url = url_busca_pessoa("", nome, uf=uf, faixa_etaria=faixa)
            except ValueError as e:
                messagebox.showerror("Jusbrasil", str(e))
                return
            webbrowser.open(url)
            self.lbl_status.configure(text="Busca por nome aberta no navegador (Jusbrasil).")
            return

        # ── Playwright: nome é obrigatório (o script pesquisa por q=nome) ──
        if not nome:
            messagebox.showerror(
                "Jusbrasil",
                "Informe o nome. O script original pesquisa no Jusbrasil por nome "
                "(q=nome) e usa o CPF/máscara para filtrar os resultados encontrados.")
            self.entry_nome.focus_set()
            return

        # ── Normaliza a máscara ('456.789' → 'XXX.456.789-XX') ──
        previa = descrever_entrada(cpf)
        if previa is None:
            messagebox.showerror("Jusbrasil", "CPF/máscara inválida.")
            self.entry_cpf.focus_set()
            return
        mascara, total = previa
        if total > LIMITE_CONFIRMACAO and not messagebox.askyesno(
            "Busca grande",
            f"A máscara {mascara} gera até {formatar_numero(total)} candidatos.\n"
            "Isso pode levar bastante tempo no Jusbrasil.\n\nDeseja continuar?",
        ):
            return

        # Limpa resultados e entra em modo "buscando"
        self._limpar_resultados()
        self._jusbrasil_stop = threading.Event()
        self._inicio = time.monotonic()
        self._set_buscando(True)
        self.progress.configure(maximum=max(1, total), value=0)
        self.lbl_status.configure(text="Jusbrasil — iniciando Playwright…")
        self.log.escrever("=" * 56)
        self.log.escrever(
            f"[*] Jusbrasil: nome={nome!r} mascara={mascara!r} "
            f"uf={uf or 'Todas'} faixa={faixa or 'Qualquer'}")

        headless = not self.var_mostrar_navegador.get()

        def _worker():
            try:
                result = asyncio.run(run_search(
                    nome=nome,
                    cpf_mask=mascara,        # ← máscara NORMALIZADA, não o valor cru
                    uf=uf,
                    idade=faixa,
                    headless=headless,
                    wait_captcha=180,
                    min_delay=3.0,
                    max_delay=10.0,
                    on_log=lambda m: self.after(0, self.log.escrever, m),
                    on_progress=lambda d: self.after(0, self._on_jusbrasil_progress, d),
                    stop_event=self._jusbrasil_stop,
                ))
                self.after(0, self._on_jusbrasil_done, result)
            except Exception as e:
                self.after(0, self.log.escrever, f"[ERRO] {type(e).__name__}: {e}", "erro")
                self.after(0, self._on_jusbrasil_done, JusbrasilResult(error=str(e)))

        self._jusbrasil_thread = threading.Thread(target=_worker, daemon=True)
        self._jusbrasil_thread.start()

    def _on_jusbrasil_progress(self, d: dict):
        stage = d.get("stage")
        if stage == "search":
            page = d.get("page", "?")
            total = d.get("total_pages", "?")
            self.lbl_status.configure(text=f"Jusbrasil — página {page}/{total}  ·  {self._decorrido()}")
        elif stage == "detail_start":
            total = d.get("total", 0)
            self.progress.configure(maximum=max(1, total), value=0)
        elif stage == "detail":
            cur = d.get("current", 0)
            tot = d.get("total", 0)
            self.progress.configure(value=cur)
            self.lbl_status.configure(text=f"Jusbrasil — detalhe {cur}/{tot}  ·  {self._decorrido()}")
        elif stage == "cpf_found":
            self.log.escrever(f"✅ CPF compatível: {d['cpf']}", "ok")

    def _on_jusbrasil_done(self, result: JusbrasilResult):
        self._jusbrasil_stop = None

        if result.error:
            self._set_buscando(False)
            self.log.escrever(f"[ERRO] {result.error}", "erro")
            self.lbl_status.configure(text="Erro na busca Jusbrasil.")
            messagebox.showerror("Jusbrasil", result.error)
            return

        if result.cpfs:
            self._preencher_resultados_jusbrasil(result.cpfs, result.matched_urls)

        self._set_buscando(False)

        if result.cancelled:
            self.log.escrever("[!] Busca cancelada pelo usuário.", "aviso")

        if result.cpfs:
            self.log.escrever(
                f"=== {len(result.cpfs)} CPF(s) identificado(s) no Jusbrasil ===", "ok")
            resumo = f"{len(result.cpfs)} CPF(s) encontrado(s) em {self._decorrido()}"
            self.lbl_status.configure(
                text=("Cancelado: " if result.cancelled else "Concluído: ") + resumo)
            self.notebook.select(0)
        else:
            self.log.escrever("[!] Nenhum CPF pôde ser identificado no Jusbrasil.", "aviso")
            self.lbl_status.configure(
                text=("Cancelado." if result.cancelled else "Concluído: 0 CPFs encontrados."))

    def _preencher_resultados_jusbrasil(self, cpfs: list[str], urls: list[str]):
        nome = self.entry_nome.get().strip()
        for cpf_fmt in cpfs:
            entry = {
                "cpf": cpf_fmt,
                "nome": nome,
                "cpf_parcial": "",
                "skPessoa": "",
                "relacao": "",
            }
            self.confirmados.append(entry)
            self.tab_conf.inserir([entry[c[0]] for c in COLUNAS])
        self._atualizar_abas()
        if self.confirmados:
            self.btn_csv.configure(state="normal")
        self.btn_txt.configure(state="normal")

    def _jusbrasil_da_linha(self, tabela: Tabela):
        sel = tabela.tree.selection()
        if not sel:
            return
        cpf = tabela.tree.set(sel[0], "cpf")
        webbrowser.open(url_busca_pessoa(cpf, tabela.tree.set(sel[0], "nome")))
        self._status(f"Jusbrasil aberto no navegador para {cpf}.")

    # ── Busca (Portal) ─────────────────────────────────────────────────────
    def _on_search(self):
        if self.searching:
            return
        if self.var_fonte.get() == FONTE_JUSBRASIL:
            self._buscar_jusbrasil()
            return
        entrada = self.var_cpf.get().strip()
        if not entrada:
            messagebox.showerror("Erro", "Informe um CPF ou máscara.")
            self.entry_cpf.focus_set()
            return

        previa = descrever_entrada(entrada)
        if previa and previa[1] > LIMITE_CONFIRMACAO and not messagebox.askyesno(
            "Busca grande",
            f"A máscara {previa[0]} gera até {formatar_numero(previa[1])} candidatos.\n"
            "Isso pode levar muito tempo e consumir muita memória.\n\nDeseja continuar?",
        ):
            return

        try:
            candidates = generate_candidates(entrada)
        except ValueError as e:
            messagebox.showerror("Erro", str(e))
            return
        try:
            workers = max(1, min(50, int(self.spin_workers.get())))
        except ValueError:
            messagebox.showerror("Erro", "Requisições simultâneas deve ser um número entre 1 e 50.")
            return

        self._limpar_resultados()
        self._cancelar.clear()
        self._falhas = 0
        self._inicio = time.monotonic()
        self._set_buscando(True)
        self.progress.configure(maximum=max(1, len(candidates)), value=0)
        self.lbl_status.configure(text=f"0 / {formatar_numero(len(candidates))}")
        self.log.escrever(f"Iniciando: {entrada} → {formatar_numero(len(candidates))} candidato(s)")

        nome = self.entry_nome.get().strip() or None
        threading.Thread(
            target=self._run_search,
            args=(candidates, nome, workers, self.var_loose.get(), self.var_insecure.get()),
            daemon=True,
        ).start()

    def cancelar(self):
        if (self._jusbrasil_stop and not self._jusbrasil_stop.is_set()
                and self._jusbrasil_thread and self._jusbrasil_thread.is_alive()):
            self._jusbrasil_stop.set()
            self.btn_cancelar.configure(state="disabled", text="Cancelando…")
            self.log.escrever("Cancelamento solicitado (Jusbrasil)…", "aviso")
            return
        if not self.searching or self._cancelar.is_set():
            return
        self._cancelar.set()
        self.btn_cancelar.configure(state="disabled", text="Cancelando…")
        self.log.escrever("Cancelamento solicitado; aguardando requisições em andamento…", "aviso")

    def _run_search(self, candidates, nome, workers, loose, insecure):
        def registro(cpf_fmt: str, r: dict) -> dict:
            return {"cpf": cpf_fmt, "nome": r["nome"], "cpf_parcial": r["cpf_parcial"],
                    "skPessoa": r["skPessoa"], "relacao": r["relacao"]}

        async def _run():
            sem = asyncio.Semaphore(workers)
            conn = aiohttp.TCPConnector(limit=workers * 2, ssl=not insecure)
            async with aiohttp.ClientSession(headers=_API_HEADERS, connector=conn) as session:
                async def process(cpf: str):
                    if self._cancelar.is_set():
                        return
                    formatted = fmt(cpf)
                    try:
                        _tot, recs, falhou = await query_term_status(session, cpf, 1, 10, sem)
                    except Exception:
                        recs, falhou = [], True

                    if falhou:
                        self.queue.put(("falha", formatted))

                    if recs:
                        if nome:
                            matches = [r for r in recs if names_match(nome, r["nome"], loose=loose)]
                            if matches:
                                self.queue.put(("found", registro(formatted, matches[0])))
                            else:
                                for r in recs:
                                    self.queue.put(("divergent", registro(formatted, r)))
                        else:
                            self.queue.put(("found", registro(formatted, recs[0])))

                    self.queue.put(("progress",))

                await asyncio.gather(*(process(c) for c in candidates))

        try:
            asyncio.run(_run())
            self.queue.put(("cancelled",) if self._cancelar.is_set() else ("done",))
        except Exception as e:
            self.queue.put(("error", str(e)))

    # ── Fila de eventos (thread de busca → UI) ────────────────────────────
    def _poll_queue(self):
        progresso = 0
        try:
            while True:
                msg = self.queue.get_nowait()
                kind = msg[0]

                if kind == "found":
                    entry = msg[1]
                    self.confirmados.append(entry)
                    self.tab_conf.inserir([entry[c[0]] for c in COLUNAS])
                    self._atualizar_abas()
                    self.log.escrever(f"✓ {entry['cpf']} — {entry['nome']}", "ok")

                elif kind == "divergent":
                    entry = msg[1]
                    self.divergentes.append(entry)
                    self.tab_div.inserir([entry[c[0]] for c in COLUNAS])
                    self._atualizar_abas()
                    self.log.escrever(f"⚠ {entry['cpf']} — {entry['nome']} (nome diverge)", "aviso")

                elif kind == "progress":
                    progresso += 1

                elif kind == "falha":
                    self._falhas += 1
                    if self._falhas <= 10:
                        self.log.escrever(f"✗ {msg[1]} — Portal não respondeu (após 3 tentativas)", "erro")
                    elif self._falhas == 11:
                        self.log.escrever("… (demais falhas omitidas do log)", "erro")

                elif kind in ("done", "cancelled"):
                    self._aplicar_progresso(progresso)
                    progresso = 0
                    self._set_buscando(False)
                    resumo = (f"{len(self.confirmados)} confirmado(s), {len(self.divergentes)} divergente(s) "
                              f"em {self._decorrido()}")
                    if self._falhas:
                        resumo += f"  ·  {self._falhas} falha(s) de rede"
                    if kind == "done":
                        self.lbl_status.configure(text=f"Concluído: {resumo}.")
                        self.log.escrever(f"Fim: {resumo}", "aviso" if self._falhas else "ok")
                        if self._falhas:
                            self.log.escrever(
                                "Atenção: candidatos que falharam não foram verificados. "
                                "Reduza as requisições simultâneas e rode de novo para cobri-los.", "aviso")
                    else:
                        self.lbl_status.configure(text=f"Cancelado: {resumo}.")
                        self.log.escrever(f"Cancelado: {resumo}", "aviso")
                    if self.confirmados:
                        self.notebook.select(0)
                    elif self.divergentes:
                        self.notebook.select(1)

                elif kind == "error":
                    self._set_buscando(False)
                    self.lbl_status.configure(text="Erro na busca.")
                    self.log.escrever(f"Erro: {msg[1]}", "erro")
                    messagebox.showerror("Erro", msg[1])

        except queue.Empty:
            pass
        self._aplicar_progresso(progresso)
        self.after(INTERVALO_FILA_MS, self._poll_queue)

    def _aplicar_progresso(self, incremento: int):
        if not incremento:
            return
        self.progress["value"] += incremento
        atual, total = int(self.progress["value"]), int(self.progress["maximum"])
        pct = atual * 100 // total if total else 0
        self.lbl_status.configure(
            text=f"{formatar_numero(atual)} / {formatar_numero(total)}  ({pct}%)  ·  {self._decorrido()}"
        )

    def _decorrido(self) -> str:
        seg = int(time.monotonic() - self._inicio)
        return f"{seg // 60}min {seg % 60:02d}s" if seg >= 60 else f"{seg}s"

    # ── Exportação ─────────────────────────────────────────────────────────
    def _on_export_csv(self):
        if not self.confirmados:
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialdir=pasta_resultados(), initialfile="confirmados.csv")
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=[c[0] for c in COLUNAS])
            writer.writeheader()
            writer.writerows(self.confirmados)
        messagebox.showinfo("Exportado", f"CSV salvo em:\n{path}")

    def _on_export_txt(self):
        if not self.confirmados and not self.divergentes:
            return
        path = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[("TXT", "*.txt")],
                                            initialdir=pasta_resultados(), initialfile="resultado.txt")
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write("cpf-finder — Portal da Transparência\n")
            f.write(f"Data: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n")
            f.write("=" * 55 + "\n\n")
            for titulo, registros in (("✅ CONFIRMADOS", self.confirmados), ("⚠️ DIVERGENTES", self.divergentes)):
                if not registros:
                    continue
                f.write(f"### {titulo} ({len(registros)})\n\n")
                for r in registros:
                    f.write(f"CPF: {r['cpf']}\n")
                    f.write(f"  Nome        : {r['nome']}\n")
                    f.write(f"  CPF (portal): {r['cpf_parcial']}\n")
                    f.write(f"  skPessoa    : {r['skPessoa']}\n")
                    if r["relacao"]:
                        f.write(f"  Relação GF  : {r['relacao']}\n")
                    f.write("\n")
        messagebox.showinfo("Exportado", f"TXT salvo em:\n{path}")
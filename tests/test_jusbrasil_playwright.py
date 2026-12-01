"""Testes das funções puras de ``jusbrasil_playwright`` (sem rede e sem abrir navegador)."""

from __future__ import annotations

import asyncio
import threading

import pytest

from jusbrasil_playwright import (
    BASE_URL,
    JusbrasilClient,
    _sleep_cancellable,
    cpf_matches,
    extract_cpf_fragments,
    fmt_cpf,
    generate_candidates,
    name_matches,
    slugify_name,
)

# CPFs de teste com dígitos verificadores válidos (amplamente usados em exemplos).
CPF_VALIDO = "52998224725"
CPF_VALIDO_2 = "11144477735"


# ── generate_candidates ─────────────────────────────────────────────────────

def test_generate_candidates_cpf_completo_valido_retorna_ele_mesmo():
    assert generate_candidates("529.982.247-25") == [CPF_VALIDO]


def test_generate_candidates_cpf_completo_com_dv_errado_retorna_vazio():
    # Os DVs digitados não batem com os calculados → nenhum candidato.
    assert generate_candidates("529.982.247-00") == []


def test_generate_candidates_meio_gera_mil_candidatos_com_dv_valido():
    candidatos = generate_candidates("XXX.982.247-XX")
    assert len(candidatos) == 1000
    assert CPF_VALIDO in candidatos
    assert all(c[3:9] == "982247" for c in candidatos)


def test_generate_candidates_aceita_asterisco_e_interrogacao_como_x():
    assert generate_candidates("***.982.247-??") == generate_candidates("XXX.982.247-XX")


def test_generate_candidates_dv_conhecido_filtra_candidatos():
    candidatos = generate_candidates("XXX.982.247-25")
    assert CPF_VALIDO in candidatos
    assert all(c.endswith("25") for c in candidatos)
    assert len(candidatos) < 1000


def test_generate_candidates_descarta_digitos_todos_iguais():
    assert generate_candidates("111.111.111-XX") == []


@pytest.mark.parametrize("mascara", ["", "123", "XXX.982.247", "529.982.247-255"])
def test_generate_candidates_tamanho_invalido_levanta_erro(mascara):
    with pytest.raises(ValueError):
        generate_candidates(mascara)


# ── cpf_matches ─────────────────────────────────────────────────────────────

def test_cpf_matches_asterisco_casa_qualquer_digito():
    assert cpf_matches(CPF_VALIDO, "***98224***")


def test_cpf_matches_digito_diferente_nao_casa():
    assert not cpf_matches(CPF_VALIDO, "***98224*00")


@pytest.mark.parametrize("observado", ["", "***982247", "***982247***"])
def test_cpf_matches_tamanho_errado_retorna_false(observado):
    assert not cpf_matches(CPF_VALIDO, observado)


# ── extract_cpf_fragments ───────────────────────────────────────────────────

def test_extract_cpf_fragments_encontra_mascarado_e_completo_sem_repetir():
    texto = (
        "Parte: Fulano, CPF ***.982.247-** e de novo ***.982.247-**; "
        "outra parte 111.444.777-35."
    )
    assert extract_cpf_fragments(texto) == ["***982247**", CPF_VALIDO_2]


def test_extract_cpf_fragments_normaliza_x_para_asterisco():
    assert extract_cpf_fragments("CPF XXX.982.247-XX") == ["***982247**"]


def test_extract_cpf_fragments_ignora_numero_maior_que_cpf():
    # Número de processo / sequência longa não pode virar CPF.
    assert extract_cpf_fragments("1234.982.247-25") == []


def test_extract_cpf_fragments_texto_sem_cpf_retorna_vazio():
    assert extract_cpf_fragments("nenhum documento aqui") == []


# ── nome ────────────────────────────────────────────────────────────────────

def test_name_matches_ignora_acento_e_caixa():
    assert name_matches("JOSÉ da Silva", "jose da silva")


def test_name_matches_nome_contido_no_outro():
    assert name_matches("Maria Aparecida", "Maria Aparecida dos Santos")


def test_name_matches_nomes_diferentes():
    assert not name_matches("Maria Aparecida", "João Carlos Pereira")


def test_name_matches_vazio_retorna_false():
    assert not name_matches("", "Maria")


def test_slugify_name_remove_acentos_e_pontuacao():
    assert slugify_name("  João D'Ávila  Júnior ") == "joao-d-avila-junior"


def test_fmt_cpf():
    assert fmt_cpf(CPF_VALIDO) == "529.982.247-25"


# ── _parse_search (JSON do Next.js, sem navegador) ──────────────────────────

def _cliente() -> JusbrasilClient:
    return JusbrasilClient(page=None, log=lambda _m: None)


def test_parse_search_extrai_hits_do_apollo_state():
    dados = {"props": {"pageProps": {"__APOLLO_STATE__": {
        "Pessoa:1": {"fields": {
            "display_name": "Fulano de Tal",
            "identification_number": "***.982.247-**",
            "url": "/nome/fulano-de-tal/cpf-1",
        }},
        "Pessoa:2": {"fields": {
            "display_name": "Sem CPF",
            "identification_number": "***.***.***-**",
            "url": "/nome/sem-cpf/cpf-2",
        }},
    }}}}
    hits = _cliente()._parse_search(dados)
    assert [h.doc_url for h in hits] == [
        f"{BASE_URL}/nome/fulano-de-tal/cpf-1",
        f"{BASE_URL}/nome/sem-cpf/cpf-2",
    ]
    assert hits[0].cpf_partial == "***982247**"
    # Máscara sem nenhum dígito não serve para filtrar → None.
    assert hits[1].cpf_partial is None


def test_parse_search_usa_seo_results_quando_apollo_vazio():
    dados = {"pageProps": {"metadata": {"seoResults": [
        {"title": "<b>Fulano</b> de Tal", "docUrl": "/nome/fulano/cpf-9"},
    ]}}}
    hits = _cliente()._parse_search(dados)
    assert len(hits) == 1
    assert hits[0].nome == "Fulano de Tal"
    assert hits[0].doc_url == f"{BASE_URL}/nome/fulano/cpf-9"


def test_parse_search_dados_invalidos_retorna_vazio():
    assert _cliente()._parse_search({}) == []
    assert _cliente()._parse_search("não é dict") == []


# ── _sleep_cancellable ──────────────────────────────────────────────────────

def test_sleep_cancellable_sem_evento_completa():
    assert asyncio.run(_sleep_cancellable(0.01, None)) is True


def test_sleep_cancellable_evento_ja_setado_retorna_false():
    evento = threading.Event()
    evento.set()
    assert asyncio.run(_sleep_cancellable(5, evento)) is False

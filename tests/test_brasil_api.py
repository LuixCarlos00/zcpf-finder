"""Testes do cliente BrasilAPI — sem rede (a abertura de URL é injetada)."""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from brasil_api import URL_BASE, consultar_cnpj_brasilapi, formatar_cnae, montar_empresa
from cnpj_ws import CnpjInvalido, CnpjNaoEncontrado, LimiteExcedido, meio_cpf

CNPJ = "33862110000111"
HOLDING = "43871668000117"

# Recorte do JSON real de GET /api/cnpj/v1/33862110000111 (dez/2026), com um sócio PJ fictício.
EXEMPLO = {
    "cnpj": CNPJ, "razao_social": "MARQUES E ETIENE PRODUCOES LTDA", "nome_fantasia": "PJQ PRODUCOES",
    "uf": "RJ", "municipio": "PARATI", "cep": "23970000", "bairro": "JABAQUARA",
    "descricao_tipo_de_logradouro": "RUA", "logradouro": "DOM JOAO VI", "numero": "669", "complemento": "",
    "capital_social": 50000, "porte": "MICRO EMPRESA", "natureza_juridica": "Sociedade Empresária Limitada",
    "descricao_identificador_matriz_filial": "MATRIZ", "descricao_situacao_cadastral": "ATIVA",
    "data_situacao_cadastral": "2023-06-14", "descricao_motivo_situacao_cadastral": "SEM MOTIVO",
    "data_inicio_atividade": "2019-06-07", "opcao_pelo_simples": False, "opcao_pelo_mei": False,
    "data_opcao_pelo_simples": "2019-06-07", "data_exclusao_do_simples": "2023-12-31",
    "ddd_telefone_1": "2488296226", "ddd_telefone_2": "", "ddd_fax": "", "email": None,
    "cnae_fiscal": 9001999,
    "cnae_fiscal_descricao": "Artes cênicas, espetáculos e atividades complementares",
    "cnaes_secundarios": [{"codigo": 5611201, "descricao": "Restaurantes e similares"}],
    "qsa": [
        {"nome_socio": "CARLOS MARQUES CAVALCANTE MOTA", "cnpj_cpf_do_socio": "***606927**",
         "identificador_de_socio": 2, "qualificacao_socio": "Sócio-Administrador",
         "data_entrada_sociedade": "2025-06-13", "faixa_etaria": "Entre 21 a 30 anos"},
        {"nome_socio": "AJE PARTICIPACOES LTDA", "cnpj_cpf_do_socio": HOLDING,
         "identificador_de_socio": 1, "qualificacao_socio": "Sócio",
         "data_entrada_sociedade": "2019-06-07", "faixa_etaria": "Não se aplica"},
    ],
}


def test_formatar_cnae():
    assert formatar_cnae(9001999) == "9001-9/99"
    assert formatar_cnae("0111301") == "0111-3/01"
    assert formatar_cnae(None) == "—"


def test_montar_empresa_com_json_real():
    emp = montar_empresa(EXEMPLO)
    assert emp.cnpj == "33.862.110/0001-11"
    assert emp.situacao == "Ativa" and emp.ativa
    assert emp.tipo == "Matriz"
    assert emp.capital_social == "R$ 50.000,00"
    assert emp.endereco == "RUA DOM JOAO VI, 669 — JABAQUARA"
    assert emp.cidade_uf == "PARATI / RJ"
    assert emp.cep == "23970-000"
    assert emp.telefones == ["(24) 8829-6226"]
    assert emp.simples == "Não (desde 07/06/2019), excluído em 31/12/2023"
    assert emp.atividade_principal.startswith("9001-9/99 — Artes cênicas")
    assert [a["tipo"] for a in emp.atividades] == ["Principal", "Secundária"]
    assert emp.inscricoes == [] and emp.atualizado_em == "—"  # a BrasilAPI não traz


def test_socios_pf_mascarado_e_pj_seguivel_pela_rede():
    pf, pj = montar_empresa(EXEMPLO).socios
    assert pf["cnpj"] == "" and pf["documento"] == "***.606.927-**"
    assert meio_cpf(pf["documento"]) == "606927"
    assert pf["tipo"] == "Pessoa Física" and pf["qualificacao"] == "Sócio-Administrador"
    assert pj["cnpj"] == HOLDING and pj["tipo"] == "Pessoa Jurídica"


def test_cnae_secundario_vazio_e_ignorado():
    emp = montar_empresa({**EXEMPLO, "cnaes_secundarios": [{"codigo": 0, "descricao": ""}]})
    assert [a["tipo"] for a in emp.atividades] == ["Principal"]


def test_json_vazio_nao_quebra():
    emp = montar_empresa({})
    assert emp.razao_social == "—" and emp.situacao == "—" and not emp.ativa
    assert emp.socios == [] and emp.atividades == [] and emp.telefones == []


# ── Consulta HTTP (abertura de URL falsa) ───────────────────────────────────

class _RespostaFalsa(io.BytesIO):
    def __init__(self, corpo: bytes):
        super().__init__(corpo)
        self.headers = {}


def _abrir_erro(codigo: int, corpo: dict, headers: dict | None = None):
    def abrir(req, timeout):
        raise urllib.error.HTTPError(req.full_url, codigo, "erro", headers or {},
                                     io.BytesIO(json.dumps(corpo).encode()))
    return abrir


def test_consultar_usa_url_da_brasilapi_sem_pontuacao():
    urls = []

    def abrir(req, timeout):
        urls.append(req.full_url)
        return _RespostaFalsa(json.dumps(EXEMPLO).encode())

    resp = consultar_cnpj_brasilapi("33.862.110/0001-11", abrir=abrir)
    assert urls == [URL_BASE + CNPJ]
    assert resp.empresa.razao_social == "MARQUES E ETIENE PRODUCOES LTDA"
    assert resp.restantes is None


@pytest.mark.parametrize("codigo, erro", [(400, CnpjInvalido), (404, CnpjNaoEncontrado)])
def test_consultar_le_mensagem_de_erro_da_brasilapi(codigo, erro):
    corpo = {"message": "CNPJ 33.862.110/0001-11 não encontrado.", "type": "not_found"}
    with pytest.raises(erro, match="não encontrado"):
        consultar_cnpj_brasilapi(CNPJ, abrir=_abrir_erro(codigo, corpo))


def test_consultar_429_usa_retry_after():
    with pytest.raises(LimiteExcedido) as exc:
        consultar_cnpj_brasilapi(CNPJ, abrir=_abrir_erro(429, {}, {"retry-after": "30"}))
    assert exc.value.segundos == 30

"""Cliente da BrasilAPI para CNPJ (https://brasilapi.com.br/docs#tag/CNPJ).

Regras observadas na API:
  - GET /api/cnpj/v1/{14 dígitos sem pontuação};
  - 400 = CNPJ inválido, 404 = não encontrado; o erro vem em ``{"message": ...}``;
  - não devolve cabeçalhos ``x-ratelimit-*`` nem documenta limite por minuto.

O JSON é "achatado" (tudo no primeiro nível, sócios em ``qsa``), diferente do CNPJ.ws.
Este módulo só traduz esse formato para :class:`cnpj_ws.Empresa`; validação, erros,
formatação e a requisição HTTP são reaproveitados de :mod:`cnpj_ws`.
"""

from __future__ import annotations

import urllib.request

from cnpj_ws import (
    Empresa,
    Resposta,
    TIMEOUT_PADRAO,
    _montar_socios,
    _sim_nao,
    _txt,
    consultar_cnpj,
    formatar_cep,
    formatar_cnpj,
    formatar_data,
    formatar_moeda,
    formatar_telefone,
    limpar_cnpj,
)

URL_BASE = "https://brasilapi.com.br/api/cnpj/v1/"

# HIPÓTESE (pendente de confirmação): a BrasilAPI não publica limite por minuto. 20/min é um
# teto de cortesia escolhido por nós para não tomar 429 do Cloudflare em redes/lotes grandes.
# Se a API começar a recusar, o 429 já recoloca o pedido na fila (ver ServicoCnpj).
LIMITE_POR_MINUTO = 20

# Campo ``identificador_de_socio`` da Receita Federal.
_TIPO_SOCIO = {1: "Pessoa Jurídica", 2: "Pessoa Física", 3: "Estrangeiro"}


def formatar_cnae(codigo) -> str:
    """Formata o código CNAE como a Receita publica (``9001999`` → ``9001-9/99``).

    Args:
        codigo (int | str | None): código numérico vindo da API.

    Returns:
        str: código formatado, o valor original se não tiver 7 dígitos, ou ``"—"`` se vazio.
    """
    d = limpar_cnpj(str(codigo or ""))
    if len(d) == 7:
        return f"{d[:4]}-{d[4]}/{d[5:]}"
    return d or "—"


def _telefone(ddd_e_numero: str | None) -> str | None:
    """A BrasilAPI junta DDD e número num campo só (``"2488296226"``)."""
    d = limpar_cnpj(ddd_e_numero or "")
    if len(d) < 10:
        return formatar_telefone(None, d) if d else None
    return formatar_telefone(d[:2], d[2:])


def _socios_no_formato_cnpj_ws(qsa: list[dict]) -> list[dict]:
    """Converte ``qsa`` para o formato que :func:`cnpj_ws._montar_socios` já sabe tratar.

    Assim a regra de "quem é empresa seguível pela rede" e a máscara de CPF ficam num lugar só.
    """
    return [{
        "cpf_cnpj_socio": s.get("cnpj_cpf_do_socio"),
        "nome": s.get("nome_socio"),
        "qualificacao_socio": {"descricao": s.get("qualificacao_socio")},
        "tipo": _TIPO_SOCIO.get(s.get("identificador_de_socio")),
        "data_entrada": s.get("data_entrada_sociedade"),
        "faixa_etaria": s.get("faixa_etaria"),
    } for s in qsa]


def _simples(dados: dict) -> str:
    texto = _sim_nao(dados.get("opcao_pelo_simples"))
    if dados.get("data_opcao_pelo_simples"):
        texto += f" (desde {formatar_data(dados['data_opcao_pelo_simples'])})"
    if dados.get("data_exclusao_do_simples"):
        texto += f", excluído em {formatar_data(dados['data_exclusao_do_simples'])}"
    return texto


def _endereco(dados: dict) -> str:
    partes = [dados.get("descricao_tipo_de_logradouro"), dados.get("logradouro")]
    endereco = " ".join(p for p in partes if p)
    if dados.get("numero"):
        endereco += f", {dados['numero']}"
    if dados.get("complemento"):
        endereco += f" — {dados['complemento']}"
    if dados.get("bairro"):
        endereco += f" — {dados['bairro']}"
    if not endereco and dados.get("nome_cidade_no_exterior"):
        endereco = dados["nome_cidade_no_exterior"]
    return endereco


def montar_empresa(dados: dict) -> Empresa:
    """Converte o JSON da BrasilAPI em :class:`cnpj_ws.Empresa`.

    A BrasilAPI não traz inscrições estaduais nem data de atualização: esses campos
    saem vazios (``[]`` e ``"—"``).

    Args:
        dados (dict): JSON retornado por ``GET /api/cnpj/v1/{cnpj}``.

    Returns:
        Empresa: dados prontos para exibir.
    """
    telefones = [t for t in (_telefone(dados.get("ddd_telefone_1")),
                             _telefone(dados.get("ddd_telefone_2"))) if t]
    fax = _telefone(dados.get("ddd_fax"))
    if fax:
        telefones.append(f"{fax} (fax)")

    atividades = []
    if dados.get("cnae_fiscal"):
        atividades.append({"codigo": formatar_cnae(dados["cnae_fiscal"]),
                           "descricao": _txt(dados.get("cnae_fiscal_descricao")), "tipo": "Principal"})
    for a in dados.get("cnaes_secundarios") or []:
        if a.get("codigo"):  # empresa sem CNAE secundário vem com [{"codigo": 0, "descricao": ""}]
            atividades.append({"codigo": formatar_cnae(a["codigo"]),
                               "descricao": _txt(a.get("descricao")), "tipo": "Secundária"})

    principal = atividades[0] if atividades else None
    situacao = _txt(dados.get("descricao_situacao_cadastral"))

    return Empresa(
        cnpj=formatar_cnpj(dados.get("cnpj") or ""),
        razao_social=_txt(dados.get("razao_social")),
        nome_fantasia=_txt(dados.get("nome_fantasia")),
        tipo=_txt(dados.get("descricao_identificador_matriz_filial")).title(),
        situacao=situacao.title() if situacao != "—" else situacao,
        data_situacao=formatar_data(dados.get("data_situacao_cadastral")),
        motivo_situacao=_txt(dados.get("descricao_motivo_situacao_cadastral")),
        abertura=formatar_data(dados.get("data_inicio_atividade")),
        porte=_txt(dados.get("porte")),
        natureza_juridica=_txt(dados.get("natureza_juridica")),
        capital_social=formatar_moeda(dados.get("capital_social")),
        simples=_simples(dados),
        mei=_sim_nao(dados.get("opcao_pelo_mei")),
        atividade_principal=f"{principal['codigo']} — {principal['descricao']}" if principal else "—",
        endereco=_txt(_endereco(dados)),
        cep=formatar_cep(dados.get("cep")),
        cidade_uf=" / ".join(p for p in (dados.get("municipio"), dados.get("uf")) if p) or "—",
        telefones=telefones,
        email=_txt(dados.get("email")).lower() if dados.get("email") else "—",
        atualizado_em="—",
        socios=_montar_socios(_socios_no_formato_cnpj_ws(dados.get("qsa") or [])),
        atividades=atividades,
        inscricoes=[],
        bruto=dados,
    )


def consultar_cnpj_brasilapi(cnpj: str, timeout: int = TIMEOUT_PADRAO,
                             abrir=urllib.request.urlopen) -> Resposta:
    """Consulta um CNPJ na BrasilAPI.

    Args:
        cnpj (str): CNPJ com ou sem pontuação.
        timeout (int): tempo máximo da requisição, em segundos.
        abrir (Callable): função de abertura de URL (injetável para testes).

    Returns:
        Resposta: empresa formatada; ``restantes`` é None (a API não informa).

    Raises:
        CnpjInvalido, CnpjNaoEncontrado, LimiteExcedido, ErroCnpj: como em
        :func:`cnpj_ws.consultar_cnpj`.
    """
    return consultar_cnpj(cnpj, timeout=timeout, abrir=abrir, url_base=URL_BASE, montar=montar_empresa)

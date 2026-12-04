"""Testes da regra de profundidade/limite da aba "Rede de empresas" (função pura, sem Tk rodando)."""

from __future__ import annotations

import pytest

from ui.aba_rede import motivo_para_nao_consultar


@pytest.mark.parametrize("max_prof, niveis_consultados", [
    (1, [0]),            # só a empresa informada
    (2, [0, 1]),         # + empresas-sócias dela
    (3, [0, 1, 2]),
    (4, [0, 1, 2, 3]),
])
def test_profundidade_n_consulta_n_andares(max_prof, niveis_consultados):
    # O nível 0 (empresa informada) sempre é consultado; a regra decide os níveis seguintes.
    consultados = [0] + [n for n in range(1, 6) if motivo_para_nao_consultar(n, max_prof, 1, 60) is None]
    assert consultados == niveis_consultados


def test_profundidade_1_marca_socias_como_fora_da_profundidade():
    assert motivo_para_nao_consultar(1, 1, 1, 60) == "Fora da profundidade"


def test_limite_de_empresas_conta_a_inicial():
    assert motivo_para_nao_consultar(1, 4, 14, 15) is None
    assert motivo_para_nao_consultar(1, 4, 15, 15) == "Limite de empresas"


def test_profundidade_tem_prioridade_sobre_limite():
    # Fora da profundidade E sem limite: o motivo mostrado é o da profundidade.
    assert motivo_para_nao_consultar(2, 2, 15, 15) == "Fora da profundidade"

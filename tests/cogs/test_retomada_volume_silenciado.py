"""PR 337: a retomada devolve o volume como volume do player, nunca como filtro.

Com o filtro, o próximo ``set_volume`` era multiplicado por ele; com 0 (silenciar pelo painel), a call ficava muda para sempre.
"""

import pytest

from tests.persistence.test_sessao_retomada_sem_voice_state import _ambiente, retomar, sessao_gravada  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.regression]


@pytest.mark.parametrize("volume", [0, 50])
async def test_resume_on_a_v3_node_restores_the_volume_without_a_volume_filter(volume):
    dados = await sessao_gravada(volume=volume)

    jogador, _no = await retomar(3, dados)

    assert "volume" not in jogador.filters
    assert ("set_volume", volume) in jogador.chamadas

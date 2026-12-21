"""O que entra das contas ligadas do Discord e quando ela sai (contrato do player, I7; PT-33, PT-34)."""

from datetime import date

import pytest

from empiremuse.rules.user_connections import Connection, expired, from_discord, from_doc, to_entries

pytestmark = pytest.mark.critical

NOW = 1_700_000_000.0  # 2023-11-14
CHANNEL = "UC" + "a" * 22


def raw(type_="youtube", id_=CHANNEL, **fields):
    return {"type": type_, "id": id_, "name": "Ana", "verified": True, "visibility": 1, "friend_sync": False} | fields


def test_so_youtube_e_spotify_uma_conta_de_cada_e_so_os_campos_guardados():
    found = from_discord(
        [raw("steam", "1"), raw("spotify", "ana.silva-1"), raw(), raw(id_="UC" + "b" * 22), "lixo", None], NOW
    )

    at = int(NOW * 1000)
    assert found == (
        Connection("youtube", CHANNEL, "Ana", at, "2023-11-14"),
        Connection("spotify", "ana.silva-1", "Ana", at, "2023-11-14"),
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"verified": False},
        {"verified": 1},
        {"visibility": 0},
        {"visibility": True},
        {"visibility": None},
        {"revoked": True},
        {"id": CHANNEL + "\n"},
        {"id": "@ana"},
        {"id": None},
    ],
)
def test_escondida_nao_verificada_revogada_ou_com_id_estranho_fica_de_fora(fields):
    assert from_discord([raw(**fields)], NOW) == ()


@pytest.mark.parametrize("id_", ["..", "a" * 65, "ana\n", ""])
def test_o_id_do_spotify_e_um_segmento_de_caminho(id_):
    assert from_discord([raw("spotify", id_)], NOW) == ()


def test_a_conta_sai_com_180_dias_sem_uso_e_o_que_esta_estragado_nao_e_lido():
    today = date(2024, 6, 29)
    kept = Connection("youtube", CHANNEL, "Ana", 1, "2024-01-02")  # 179 dias
    entry = to_entries([kept])[0]

    assert from_doc({"connections": [entry]}, today) == (kept,)
    assert expired({**entry, "last_used_day": "2024-01-01"}, today)
    for broken in ({"last_used_day": None}, {"id": "x"}, {"type": ["youtube"]}, {"linked_at": "1"}, {"name": 3}):
        assert from_doc({"connections": [{**entry, **broken}]}, today) == ()
    assert from_doc({"connections": "x"}, today) == from_doc(None, today) == ()

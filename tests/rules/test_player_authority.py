"""Quem termina a música, volta, para ou avança no player (núcleo 4b) e quem passa pela regra de DJ (núcleo 2b). Regra pura."""

import pytest

from empiremuse.player.authority import (
    Door,
    EndAction,
    Standing,
    control_power,
    end_door,
    may_name_dj,
    radio_back,
    real_dj,
    seek_door,
)

NOBODY = Standing()
ACTORS = {
    "real_dj": Standing(dj_role=True),
    "staff": Standing(staff=True),
    "move_members": Standing(move_members=True),
    "named": Standing(named=True),
    "requester": Standing(requester=True),
    "creator": Standing(creator=True),
    "self_promoted": Standing(auto_dj=True),
    "nobody": NOBODY,
}


@pytest.mark.critical
@pytest.mark.parametrize(
    ("who", "expected"),
    [("real_dj", True), ("staff", True), ("move_members", True), ("named", True)]
    + [(who, False) for who in ("requester", "creator", "self_promoted", "nobody")],
)
def test_real_dj_never_counts_who_started_the_player_or_the_automatic_list(who, expected):
    assert real_dj(ACTORS[who]) is expected


@pytest.mark.critical
@pytest.mark.parametrize(
    ("who", "expected"),
    [("real_dj", True), ("staff", True), ("move_members", True)]
    + [(who, False) for who in ("named", "requester", "creator", "self_promoted", "nobody")],
)
def test_who_may_name_or_remove_djs(who, expected):
    """``/add_dj`` e ``/remove_dj``: staff, mover membros ou o cargo DJ; nem quem foi nomeado nem quem começou o player."""
    assert may_name_dj(ACTORS[who]) is expected


# Cada porta do núcleo 4b, por ator: skip, back, stop com músicas de outros, stop sem elas, jump.
END_TABLE = {
    "real_dj": (Door.DIRECT, Door.DIRECT, Door.DIRECT, Door.DIRECT, Door.DIRECT),
    "named": (Door.DIRECT, Door.DIRECT, Door.DIRECT, Door.DIRECT, Door.DIRECT),
    "requester": (Door.DIRECT, Door.VOTE, Door.VOTE, Door.DIRECT, Door.FORBID),
    "creator": (Door.VOTE, Door.VOTE, Door.VOTE, Door.VOTE, Door.FORBID),
    "self_promoted": (Door.VOTE, Door.VOTE, Door.VOTE, Door.VOTE, Door.FORBID),
    "nobody": (Door.VOTE, Door.VOTE, Door.VOTE, Door.VOTE, Door.FORBID),
}


@pytest.mark.critical
@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("who", list(END_TABLE))
def test_each_door_of_core_4b_by_actor_restricted_or_not(who, restricted):
    standing = ACTORS[who]._replace(restricted=restricted)
    skip, back, stop_shared, stop_alone, jump = END_TABLE[who]
    if restricted and who == "requester":
        stop_alone = Door.VOTE  # no modo restrito parar é do DJ; pular a própria música segue direto
    assert end_door(EndAction.SKIP, standing, others_in_queue=True) is skip
    assert end_door(EndAction.BACK, standing, others_in_queue=False) is back
    assert end_door(EndAction.STOP, standing, others_in_queue=True) is stop_shared
    assert end_door(EndAction.STOP, standing, others_in_queue=False) is stop_alone
    assert end_door(EndAction.JUMP, standing, others_in_queue=False) is jump


@pytest.mark.critical
@pytest.mark.parametrize(
    ("who", "restricted", "allowed", "promote"),
    [
        ("real_dj", True, True, False),
        ("named", True, True, False),
        ("creator", True, True, False),
        ("self_promoted", True, True, False),
        ("staff", True, True, False),
        ("nobody", True, False, False),
        ("requester", True, False, False),
        ("nobody", False, True, True),
    ],
)
def test_the_dj_rule_lets_everybody_through_outside_restricted_mode(who, restricted, allowed, promote):
    power = control_power(ACTORS[who]._replace(restricted=restricted), call_has_dj=False)
    assert (power.allowed, power.would_promote) == (allowed, promote)


@pytest.mark.critical
def test_nobody_is_promoted_while_the_call_already_has_a_dj():
    assert control_power(NOBODY, call_has_dj=True) == (True, False)


@pytest.mark.critical
@pytest.mark.parametrize(
    ("who", "restricted", "near", "expected"),
    [
        ("requester", True, False, Door.DIRECT),  # dentro da própria música, modo restrito também
        ("requester", True, True, Door.DIRECT),
        ("real_dj", True, True, Door.DIRECT),
        ("nobody", True, False, Door.FORBID),
        ("nobody", False, False, Door.DIRECT),  # regra de DJ fora do modo restrito
        ("nobody", False, True, Door.VOTE),  # perto do fim é pular: vota
        ("creator", False, True, Door.VOTE),
        ("self_promoted", True, True, Door.VOTE),
    ],
)
def test_seek_moves_directly_or_counts_as_a_skip_vote_near_the_end(who, restricted, near, expected):
    standing = ACTORS[who]._replace(restricted=restricted)
    assert seek_door(standing, near_end=near, call_has_dj=True) is expected


@pytest.mark.critical
@pytest.mark.parametrize(
    ("standing", "leave_radio", "code"),
    [
        (Standing(dj_role=True), False, "radio_confirm_required"),
        (Standing(dj_role=True, restricted=True), True, None),
        (NOBODY, False, None),  # vota, sem confirmar
        (Standing(requester=True, restricted=True), True, "forbidden"),
    ],
)
def test_back_on_the_radio(standing, leave_radio, code):
    door = end_door(EndAction.BACK, standing, others_in_queue=False)

    refused = radio_back(standing, door, playing=True, queued=False, leave_radio=leave_radio)

    assert (refused.code if refused else None) == code

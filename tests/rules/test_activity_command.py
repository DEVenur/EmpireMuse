"""Os servidores do ``/player``: um engano na lista nunca publica o comando em todo lugar."""

import pytest

from empiremuse.rules.activity_command import EVERYWHERE, command_guilds

pytestmark = pytest.mark.critical

A, B = 555_000_000_000_000_001, 555_000_000_000_000_002


@pytest.mark.parametrize(
    ("raw", "guilds", "invalid"),
    [
        ("", (), 0),
        (None, (), 0),
        (f" {A} ,, {B},{A}", (A, B), 0),
        (A, (A,), 0),
        (" All ", EVERYWHERE, 0),
        (f"all,{A}", (A,), 1),
        (f"{A}||{B}", (), 1),
        ("-1,todos,0123456789012345678,٥٥٥٠٠٠٠٠٠٠٠٠٠٠٠٠٠٠١", (), 4),
    ],
)
def test_the_list_of_servers(raw, guilds, invalid):
    assert command_guilds(raw) == (guilds, invalid)

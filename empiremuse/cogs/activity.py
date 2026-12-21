"""``/player``: abre o player dentro do Discord (a Activity, contrato do player, núcleo 6). Só no bot principal e só em servidor.

O comando nasce no ``setup``, e não numa classe de cog, porque quase sempre não existe: precisa de ``ACTIVITY_ENABLED`` e de
``ACTIVITY_COMMAND_GUILDS``. Assim ele também não vai para os dados públicos do site enquanto a Activity não é distribuída. Quem publica
é a sincronização segura (``utils/command_sync``), que não toca no comando de entrada (tipo 4).

A resposta é a do tipo 12, que o disnake 2.12 não tem: vai crua, pelo mesmo caminho das outras respostas dele. O endereço dela leva o
token da interação, então nenhuma falha é registrada com texto ou traceback: só o tipo do erro.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import disnake
from disnake.enums import try_enum
from disnake.ext import commands
from disnake.webhook.async_ import async_context

from empiremuse.i18n import localized
from empiremuse.rules.activity_command import EVERYWHERE, command_guilds
from empiremuse.utils.app_profile import public_panel_url

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore

logger = logging.getLogger(__name__)

COMMAND = "player"
LAUNCH_ACTIVITY = 12
# O Discord só aceita a primeira resposta em 3 s: o que sobra da abertura fica para o idioma (até 0,8 s) e a mensagem com o link.
LAUNCH_SECONDS = 1.2
REPLY_SECONDS = 0.8


async def launch(inter: disnake.ApplicationCommandInteraction) -> None:
    """Pede ao Discord que abra a Activity e marca a interação como respondida, para nada responder de novo."""
    await async_context.get().create_interaction_response(
        inter.id, inter.token, session=inter._session, type=LAUNCH_ACTIVITY
    )
    inter.response._response_type = try_enum(disnake.InteractionResponseType, LAUNCH_ACTIVITY)


async def refuse(inter: disnake.ApplicationCommandInteraction) -> None:
    """A Activity não abriu: só quem chamou vê, com o link do painel (se ele existe)."""
    pool = inter.bot.pool
    tr = await pool.i18n.for_guild_within(inter.guild)
    url = public_panel_url(pool)
    text = tr("activity.failed", url=url) if url else tr("activity.failed_no_panel")
    # Com prazo: se a abertura foi cancelada no meio, a trava do disnake desta interação pode nunca abrir.
    await asyncio.wait_for(inter.response.send_message(text, ephemeral=True), REPLY_SECONDS)


async def player(inter: disnake.ApplicationCommandInteraction) -> None:
    try:
        await asyncio.wait_for(launch(inter), LAUNCH_SECONDS)
        return
    except Exception as error:  # noqa: BLE001 - qualquer falha cai no link do painel
        logger.warning("A Activity não abriu no servidor [%s]: %s", inter.guild_id, _reason(error))
    try:
        await refuse(inter)
    except Exception as error:  # noqa: BLE001 - a interação venceu ou já foi respondida: não há a quem avisar
        logger.warning("Sem resposta para o /player no servidor [%s]: %s", inter.guild_id, _reason(error))


def _reason(error: Exception) -> str:
    if isinstance(error, disnake.HTTPException):
        return f"HTTP {error.status}, código {error.code}"
    return type(error).__name__


def setup(bot: BotCore) -> None:
    if bot.is_reserve or not bot.config["ACTIVITY_ENABLED"]:
        return
    guilds, invalid = command_guilds(bot.config["ACTIVITY_COMMAND_GUILDS"])
    if invalid:
        logger.error("ACTIVITY_COMMAND_GUILDS: %s valor(es) que não são IDs de servidor foram ignorados.", invalid)
    if not guilds:
        return
    # ``contexts`` e ``install_types`` só existem em comando global.
    scope: dict[str, Any] = (
        {
            "contexts": disnake.InteractionContextTypes(guild=True),
            "install_types": disnake.ApplicationInstallTypes(guild=True),
        }
        if guilds == EVERYWHERE
        else {"guild_ids": guilds}
    )
    bot.add_slash_command(
        commands.slash_command(
            name=localized("cmd.player.name"),
            description=localized("cmd.player.description"),
            extras={"skip_music_bot": True},  # abre a tela, não toca: não depende de haver bot de música livre
            **scope,
        )(player)
    )


def teardown(bot: BotCore) -> None:
    bot.remove_slash_command(COMMAND)

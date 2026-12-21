"""Os cliques dos pedidos que esperam o DJ (``queue_approval``): o aviso do chat abre a lista numa resposta que só quem clicou vê, e lá o DJ
aceita ou recusa. Cada clique passa pelo ``PlayerControlService``, que confere de novo quem é DJ; quem pediu só retira o próprio.
"""

from __future__ import annotations

from typing import Any

import disnake
from disnake.ext import commands

from empiremuse.music_cog.player_control import control_of, refusal
from empiremuse.player.results import Actor, Refused, Result
from empiremuse.utils.music import request_ui
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.request_ui import ACCEPT, LIST, PICK, WITHDRAW, Click, parse_click

QUIET = disnake.AllowedMentions.none()


OUTSIDE = ("not_in_voice", "no_player", "other_call", "ambiguous_call")


def _actor(interaction: Any, click: Click) -> Actor:
    return Actor(interaction.author.id, "button", interaction.guild_id, click.bot_id)


class PendingRequestsMixin:
    bot: Any

    @commands.Cog.listener("on_button_click")
    async def pending_request_button(self, interaction: disnake.MessageInteraction) -> None:
        await self._pending_request_click(interaction)

    @commands.Cog.listener("on_dropdown")
    async def pending_request_pick(self, interaction: disnake.MessageInteraction) -> None:
        await self._pending_request_click(interaction)

    async def _pending_request_click(self, interaction: disnake.MessageInteraction) -> None:
        click = parse_click(interaction.data.custom_id)
        if click is None:
            return
        # o aviso é público: a lista abre numa resposta só de quem clicou. O resto edita a mensagem do botão
        if click.action == LIST:
            await interaction.response.defer(ephemeral=True, with_message=True)
        else:
            await interaction.response.defer()
        tr = await self.bot.pool.i18n.for_guild(interaction.guild)
        try:
            if click.action == WITHDRAW:
                await self._withdraw(interaction, click, tr)
                return
            payload = await self._pending_request_list(interaction, click, tr)
            await interaction.edit_original_message(**payload, allowed_mentions=QUIET)
        except Exception as error:
            self.bot.dispatch("interaction_player_error", interaction, error)

    async def _withdraw(self, interaction: Any, click: Click, tr: Any) -> None:
        """A resposta de quem pediu pode ser pública (``/play``): só muda se o pedido saiu; a recusa vai só para quem clicou."""
        result = await control_of(self).request_decide(_actor(interaction, click), click.request_id, False)
        text = self._decided(tr, result, interaction, accepted=False)
        if isinstance(result, Refused):
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=QUIET)
            return
        try:
            await interaction.edit_original_message(content=text, embeds=[], components=[], allowed_mentions=QUIET)
        except disnake.NotFound:
            pass  # no canal da Jukebox com limpeza, a resposta sai junto com o pedido

    async def _pending_request_list(self, interaction: Any, click: Click, tr: Any) -> dict[str, Any]:
        service, actor = control_of(self), _actor(interaction, click)
        chosen, note = "", ""
        if click.action == PICK:
            chosen = interaction.data.values[0] if interaction.data.values else ""
        elif click.action != LIST:
            accepted = click.action == ACCEPT
            result = await service.request_decide(actor, click.request_id, accepted)
            note = self._decided(tr, result, interaction, accepted=accepted)
        requests = await service.requests_for_dj(actor)
        if isinstance(requests, Refused):  # deixou de ser DJ, ou saiu da call, com a lista aberta
            return {"content": self._why(tr, requests, interaction), "embeds": [], "components": []}
        return request_ui.list_payload(tr, requests, click.bot_id, chosen, note)

    def _decided(self, tr: Any, result: Result, interaction: Any, *, accepted: bool) -> str:
        if isinstance(result, Refused):
            return self._why(tr, result, interaction)
        request = result.fields["requested"]
        title = request_ui.label(tr, request)
        if not accepted:
            mine = request.user_id == interaction.author.id
            return tr("player.requests.withdrawn" if mine else "player.requests.refused", title=title)
        if not result.fields["added"]:
            return tr("player.control.already_queued")
        text = tr("player.requests.accepted", title=title, user=f"<@{request.user_id}>")
        skipped = result.fields["skipped"]
        return f"{text}\n-# {tr('player.control.queue_skipped', count=skipped)}" if skipped else text

    @staticmethod
    def _why(tr: Any, refused: Refused, interaction: Any) -> str:
        """A recusa em palavras, na própria resposta: o clique não é um comando, então não vai ao tratador de erros."""
        if refused.fields.get("reason") == "not_dj":
            return tr("player.requests.only_dj")
        if refused.fields.get("reason") == "live":
            return tr("player.requests.radio_on")
        if refused.code in OUTSIDE:
            return tr("player.requests.join_call")
        error = refusal(tr, refused, inter=interaction)
        return error.text if isinstance(error, GenericError) else tr("player.control.busy")

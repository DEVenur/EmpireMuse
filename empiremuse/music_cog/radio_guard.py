"""O ponto único do pedido de música com a Jukebox no modo rádio (T-434 §2.2, P3/Q3): toda superfície que põe música na fila chama isto antes.

``/play`` (barra, prefixo e os componentes que passam por ele), o pedido digitado no canal da Jukebox, "Adicionar na fila" dos embeds e
``/readd``. O ⏮ só pergunta por aqui (``ask_leave_radio``): quem decide e para a rádio é o ``PlayerControlService``. Fora de R não faz
nada. Em R, antes de qualquer efeito, o autor vê o passo de confirmação (desvio 4 da J2a, P3 "avisa antes"):

- variante A (DJ/admin, ou um voto que passaria no ato): "Parar a rádio e tocar" / "Cancelar";
- variante B (membro, com votação): "Abrir votação" / "Cancelar" (plano B: o voto decide só sair de R; se passar, ele pede de novo);
- sem confirmação, recusa direta: modo restrito, votação já aberta, autor em espera.

A prévia só escolhe o texto. Quem decide e para a rádio é o ``enqueue`` (``jukebox_radio.leave_for_music``, sob o lock [s3]), no mesmo passo
em que a música entra: um pedido recusado, ou que abre a votação, nunca para a rádio. Só o autor responde, o alvo nunca vai
no ``custom_id`` e a espera é a do ``wait_for`` que o ``play`` já usa (45 s). Quem esperou foi só o autor, na própria corrotina: nada fica guardado
para os outros votarem.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Optional

import disnake

from empiremuse.player.preparing import request_of
from empiremuse.player.results import Actor, Done, Refused
from empiremuse.utils.music.errors import GenericError

logger = logging.getLogger(__name__)

CONFIRM_TIMEOUT_S = 45
CLOSED_GRACE_S = 5.0  # depois de fechado, o passo ainda é lembrado um instante: o ouvinte não confunde o clique do autor com o de outro
_PENDING: dict[
    str, tuple[int, float]
] = {}  # id do pedido → (autor, quando expira): o ouvinte responde a quem NÃO é o autor


def _sweep(now: float) -> None:
    """Tira os passos expirados (chamado ao abrir e ao consultar um passo: o registro nunca cresce sem limite, Sentinela N2)."""
    for key, (_, until) in list(_PENDING.items()):
        if until < now:
            _PENDING.pop(key, None)


def pending_author(request_id: str, now: Optional[float] = None) -> Optional[int]:
    """O autor de um passo de confirmação ainda aberto (``None`` se não há, ou já expirou)."""
    _sweep(time.monotonic() if now is None else now)
    entry = _PENDING.get(request_id)
    return entry[0] if entry is not None else None


def receiving_client(inter: Any, bot: Any) -> Any:
    """O cliente que recebe o clique na mensagem de confirmação: o que recebeu o pedido (``inter.bot`` em interação e no prefixo), nunca o bot
    do player, que no pool pode ser outro (Crivo MA-N1). A mensagem do canal da Jukebox não tem ``.bot``: vale o bot do cog que a leu."""
    return getattr(inter, "bot", None) or bot


def radio_mode_request(pool: Any, inter: Any) -> bool:
    """O pedido de música cai num player em R? Para o ``/play`` adiar de forma efêmera ANTES do ``defer`` (Crivo MI-N1): a 1ª resposta herda a
    visibilidade do ``defer``, e o passo de confirmação tem de ser só do autor."""
    from empiremuse.utils.music.checks import resolve_player

    try:
        resolved = resolve_player(pool, inter.guild_id, inter.author)
    except Exception:  # noqa: BLE001 - sem como saber, o adiamento segue o de sempre
        return False
    return resolved is not None and getattr(resolved[1], "radio_mode", None) is not None


def _request_id(inter: Any) -> str:
    return str(getattr(inter, "id", None) or getattr(getattr(inter, "message", None), "id", ""))


async def _send(inter: Any, payload: dict[str, Any]) -> Any:
    """Efêmera em interação (barra e componentes); resposta à mensagem no prefixo e no canal da Jukebox (prefixo não tem efêmero)."""
    if isinstance(inter, disnake.Interaction):
        if inter.response.is_done():
            return await inter.followup.send(**payload, ephemeral=True, wait=True)
        await inter.response.send_message(**payload, ephemeral=True)
        return await inter.original_message()
    message = getattr(inter, "message", None) or inter
    return await message.reply(**payload, mention_author=False, allowed_mentions=disnake.AllowedMentions.none())


async def _close(target: Any, text: str, *, clicked: bool) -> None:
    """Fecha o passo: só o texto do resultado, sem botão."""
    try:
        if clicked:
            await target.edit_original_message(content=text, components=[])
        else:
            await target.edit(content=text, components=[])
    except disnake.HTTPException:
        pass  # a mensagem foi apagada (ou o canal sumiu): o resultado já valeu
    except Exception as error:  # noqa: BLE001 - o resultado já valeu; só o tipo vai ao log
        logger.warning("Passo de confirmação do modo rádio não fechado (%s)", type(error).__name__)


async def _ask(
    pool: Any,
    bot: Any,
    inter: Any,
    player: Any,
    member: Any,
    vote: bool,
    *,
    wait_for: Optional[Callable[..., Awaitable[Any]]],
    clock: Callable[[], float],
) -> Any:
    """Mostra o passo e espera o autor: o clique em confirmar, ou ``None`` (cancelado ou expirado, com o passo já fechado)."""
    from empiremuse.rules.radio_mode import VOTE_TTL_S
    from empiremuse.utils.music import jukebox_ui

    jukebox, tr = pool.radio.jukebox, player.tr
    view = jukebox.view(player)
    request_id = _request_id(inter)

    def payload(disabled: bool = False) -> dict[str, Any]:
        return jukebox_ui.leave_confirm(
            tr,
            request_id=request_id,
            station_name=view.name if view is not None else "",
            vote=vote,
            seconds=VOTE_TTL_S,
            disabled=disabled,
        )

    message = await _send(inter, payload())
    _sweep(clock())
    _PENDING[request_id] = (member.id, clock() + 2 * CONFIRM_TIMEOUT_S)
    prefix = f"{jukebox_ui.LEAVE_PREFIX}{request_id}:"

    def check(click: Any) -> bool:
        custom_id = str(getattr(getattr(click, "data", None), "custom_id", ""))
        return custom_id.startswith(prefix) and getattr(click.author, "id", None) == member.id

    try:
        click = await (wait_for or receiving_client(inter, bot).wait_for)(
            "button_click", timeout=CONFIRM_TIMEOUT_S, check=check
        )
    except asyncio.TimeoutError:
        await _close(message, tr("jukebox.radio.leave.timeout"), clicked=False)
        return None
    finally:
        _PENDING[request_id] = (
            member.id,
            clock() + CLOSED_GRACE_S,
        )  # fechado: some logo (Sentinela N2), sem corrida com o ouvinte
    choice = str(click.data.custom_id).rsplit(":", 1)[-1]
    await click.response.edit_message(**payload(disabled=True))  # processando: botões desativados até o resultado
    if choice == jukebox_ui.LEAVE_CANCEL:
        await _close(click, tr("jukebox.radio.leave.cancelled"), clicked=True)
        return None
    return click


async def ask_leave_radio(
    pool: Any,
    bot: Any,
    inter: Any,
    player: Any,
    *,
    wait_for: Optional[Callable[..., Awaitable[Any]]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """O ``back`` de quem o ``PlayerControlService`` já deixou voltar direto: só pergunta. ``True`` = confirmou; quem para a rádio é o
    serviço, na mesma ação e sem outra porta."""
    member = player.guild.get_member(inter.author.id) or inter.author
    click = await _ask(pool, bot, inter, player, member, False, wait_for=wait_for, clock=clock)
    if click is None:
        return False
    await _close(click, player.tr("jukebox.radio.leave.confirmed"), clicked=True)
    return True


@dataclass(frozen=True)
class RadioPass:
    """Um pedido que pode seguir. ``epoch``: o ``radio_epoch`` do player quando a pessoa respondeu; outra rádio desde então descarta o
    pedido. ``click``: ela confirmou que a rádio pare, e o passo fica aberto até se saber o que aconteceu. ``player``: o que perguntou; o
    ``epoch`` só conta as rádios dele, então a resposta não vale para outro que tomou o lugar."""

    epoch: Optional[int] = None
    click: Any = None
    player: Any = field(default=None, compare=False, repr=False)


async def confirm_leave_radio(
    pool: Any,
    bot: Any,
    inter: Any,
    player: Any,
    *,
    wait_for: Optional[Callable[..., Awaitable[Any]]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[RadioPass]:
    """Só pergunta: quem para a rádio é o ``enqueue``, no mesmo passo em que a música entra (``enqueue_songs``). ``None`` = parar em
    silêncio (cancelado, expirado ou player encerrado: a mensagem já disse), e o pedido não promove ninguém a DJ. ``GenericError`` =
    recusa direta, sem confirmação."""
    from empiremuse.utils.music.checks import drop_dj

    passed = await _ask_for_song(pool, bot, inter, player, wait_for=wait_for, clock=clock)
    if passed is None:
        drop_dj(inter)
    return passed


async def _ask_for_song(
    pool: Any,
    bot: Any,
    inter: Any,
    player: Any,
    *,
    wait_for: Optional[Callable[..., Awaitable[Any]]],
    clock: Callable[[], float],
) -> Optional[RadioPass]:
    from empiremuse.rules.radio_mode import Decision
    from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused

    jukebox = getattr(getattr(pool, "radio", None), "jukebox", None)
    if jukebox is None or getattr(player, "radio_mode", None) is None:
        return RadioPass(getattr(player, "radio_epoch", None), player=player)
    tr = player.tr
    member = player.guild.get_member(inter.author.id) or inter.author
    if await pool.player_control.needs_approval(player, member):
        # o pedido vai esperar o DJ, e um pedido assim não para a rádio
        return RadioPass(player.radio_epoch, player=player)
    try:
        decision = await jukebox.leave_preview(member, player)
    except RadioRefused as refused:
        key, fields = refused.key, refused.fields  # só a chave e os campos do controlador, nunca o texto de uma exceção
    else:
        key, fields = "", {}
    if key:
        raise GenericError(tr(key, **fields))
    if decision is None:
        return RadioPass(player.radio_epoch, player=player)
    click = await _ask(pool, bot, inter, player, member, decision is Decision.VOTE, wait_for=wait_for, clock=clock)
    if click is None:
        return None
    if player.radio_mode is not None:
        return RadioPass(player.radio_epoch, click, player)
    # a rádio acabou nos 45 s; se o player foi destruído no meio, o pedido não segue sobre ele (Sentinela N1)
    passed = RadioPass(player.radio_epoch, player=player) if _alive(player) else None
    await _close(
        click, tr("jukebox.radio.leave.already_off" if passed else "jukebox.radio.player_closed"), clicked=True
    )
    return passed


def _alive(player: Any) -> bool:
    """O player ainda é o da guild e não está fechando."""
    return not player.is_closing and player.bot.music.players.get(player.guild.id) is player


async def enqueue_songs(
    service: Any,
    actor: Actor,
    inter: Any,
    player: Any,
    passed: RadioPass,
    tracks: Sequence[Any],
    *,
    announce: Callable[[Any, Any], Awaitable[None]],
    answer: Optional[Callable[[dict[str, Any]], Awaitable[Any]]] = None,
    cleanup: bool = False,
    **order: Any,
) -> bool:
    """O pedido de um comando ou botão que passou pela porta (``order``: o resto do ``enqueue``). ``True`` = as músicas entraram;
    ``False`` = abriu a votação da rádio, e o passo já disse, ou o pedido espera o DJ: aí a resposta é "pedido enviado", por ``answer``, e
    não o ``announce``; com ``cleanup`` ela sai do chat quando o pedido acaba. Uma recusa levanta o erro dela, com o passo fechado."""
    from empiremuse.music_cog.player_control import finish
    from empiremuse.utils.music.checks import drop_dj
    from empiremuse.utils.music.request_ui import sent_payload

    async def say(player: Any, done: Any) -> None:
        if done.fields["placed"] != "request":
            await announce(player, done)
            return
        payload = sent_payload(player.tr, done.fields["requested"], player.bot.user.id)
        if "cap" in done.fields:
            count = len(done.fields["requested"].tracks)
            note = player.tr("player.requests.queue_cap", count=count, limit=done.fields["cap"])
            payload = {**payload, "content": f"{payload['content']}\n-# {note}"}
        sent = await (answer(payload) if answer is not None else _send(inter, payload))
        if cleanup:
            service.tie_answer(player, done.fields["requested"].id, sent)

    result = None
    try:
        result = await service.enqueue(
            actor,
            tracks,
            leave_radio=passed.click is not None,
            radio_epoch=passed.epoch,
            radio_player=passed.player,
            request=request_of(inter),
            announce=say,
            **order,
        )
    finally:
        voting = isinstance(result, Refused) and result.fields.get("reason") == "vote_opened"
        if passed.click is not None:
            waiting = isinstance(result, Done) and result.fields["placed"] == "request"
            await _close(passed.click, _outcome(player, voting, waiting), clicked=True)
    if voting:
        drop_dj(inter)
        return False
    await finish(inter, player, result)
    return result.fields["placed"] != "request"


def _outcome(player: Any, voting: bool, waiting: bool = False) -> str:
    from empiremuse.rules.radio_mode import VOTE_TTL_S

    if voting:
        return player.tr("jukebox.radio.vote.opened", channel=f"<#{player.text_channel.id}>", seconds=VOTE_TTL_S)
    if player.is_closing:
        return player.tr("jukebox.radio.player_closed")
    if player.radio_mode is None:
        return player.tr("jukebox.radio.leave.stopped")
    return player.tr("jukebox.radio.leave.waits_dj" if waiting else "jukebox.radio.leave.cancelled")


async def answer_stray_click(interaction: Any, tr_of: Callable[[], Awaitable[Callable[..., str]]]) -> bool:
    """O clique num passo de confirmação de outra pessoa (a resposta do prefixo é pública): recusa efêmera, sem efeito. ``True`` se respondeu.

    O autor é lido ANTES de qualquer ``await``: o clique do próprio autor nunca recebe uma segunda resposta."""
    from empiremuse.utils.music import jukebox_ui

    custom_id = str(getattr(getattr(interaction, "data", None), "custom_id", ""))
    if not custom_id.startswith(jukebox_ui.LEAVE_PREFIX):
        return False
    request_id = custom_id[len(jukebox_ui.LEAVE_PREFIX) :].rsplit(":", 1)[0]
    author = pending_author(request_id)
    if author is not None and author == interaction.author.id:
        return False  # é do autor: quem responde é o ``wait_for``
    key = "jukebox.radio.leave.not_author" if author is not None else "jukebox.radio.leave.timeout"
    tr = await tr_of()
    await interaction.send(tr(key), ephemeral=True)
    return True

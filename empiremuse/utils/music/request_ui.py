"""Os pedidos que esperam o DJ no Discord: o aviso no chat do player, a lista que só o DJ abre e a resposta de quem pediu. Só monta texto e
componentes e escreve o aviso; quem decide é o ``PlayerControlService`` (``player/requests``).

O aviso é público e diz só que há pedidos: nem nomes nem músicas. É um por player, do primeiro pedido até o último sair. O ``custom_id`` leva a ação, o bot que toca e o id do pedido; nada disso é confiado: o serviço procura o pedido
só no player da call de quem clicou.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

import disnake

from empiremuse.rules.i18n import fit
from empiremuse.rules.text import external_text

if TYPE_CHECKING:
    from empiremuse.player.requests import Request

PREFIX = "muse:req:v1:"
LIST, PICK, ACCEPT, REFUSE, WITHDRAW = "list", "pick", "yes", "no", "drop"
TITLE_LIMIT = 80
NOTICE_GAP_S = 60  # pedir e retirar em série não enche o chat de avisos
DELETE_RETRY_S = 30
DELETE_TRIES = 3  # depois disto a mensagem fica no chat: o bot deve ter perdido o canal

logger = logging.getLogger(__name__)

Tr = Callable[..., str]


class Click(NamedTuple):
    """O que um ``custom_id`` daqui pede."""

    action: str
    bot_id: int
    request_id: str


def custom_id(action: str, bot_id: int, request_id: str = "") -> str:
    return f"{PREFIX}{action}:{bot_id}:{request_id}"


def parse_click(value: str) -> Optional[Click]:
    """``None``: não é um botão daqui."""
    if not value.startswith(PREFIX):
        return None
    action, bot_id, request_id = (value.removeprefix(PREFIX).split(":", 2) + ["", ""])[:3]
    known = action in (LIST, PICK, ACCEPT, REFUSE, WITHDRAW) and bot_id.isascii() and bot_id.isdigit()
    return Click(action, int(bot_id), request_id) if known else None


def label(tr: Tr, request: Request, *, markdown: bool = True) -> str:
    """O título da primeira música e quantas vêm com ela."""
    title = external_text(request.tracks[0].title, TITLE_LIMIT, markdown=markdown) or "—"
    more = len(request.tracks) - 1
    return tr("player.requests.many", title=title, count=more) if more else title


def _button(text: str, style: disnake.ButtonStyle, action: str, bot_id: int, request_id: str = "") -> Any:
    return disnake.ui.Button(label=fit(text, 80), style=style, custom_id=custom_id(action, bot_id, request_id))


def sent_payload(tr: Tr, request: Request, bot_id: int) -> dict[str, Any]:
    """A resposta de quem pediu, com o botão de retirar."""
    content = tr("player.requests.sent", title=label(tr, request))
    return {
        "content": content,
        "components": [
            _button(tr("player.requests.withdraw"), disnake.ButtonStyle.secondary, WITHDRAW, bot_id, request.id)
        ],
    }


def list_payload(tr: Tr, requests: Sequence[Request], bot_id: int, chosen: str = "", note: str = "") -> dict[str, Any]:
    """A lista efêmera do DJ: os pedidos, a escolha e, com um escolhido, Aceitar e Recusar. ``note``: o que acabou de acontecer."""
    lines = [note, ""] if note else []
    if not requests:
        return {"content": "\n".join([*lines, tr("player.requests.empty")]), "embeds": [], "components": []}
    rows = [f"`{n}.` {label(tr, request)} · <@{request.user_id}>" for n, request in enumerate(requests, 1)]
    embed = disnake.Embed(title=tr("player.requests.title"), description="\n".join(rows))
    options = [
        disnake.SelectOption(
            label=fit(f"{n}. {label(tr, request, markdown=False)}", 100), value=request.id, default=request.id == chosen
        )
        for n, request in enumerate(requests, 1)
    ]
    select = disnake.ui.StringSelect(
        custom_id=custom_id(PICK, bot_id), placeholder=fit(tr("player.requests.pick"), 150), options=options
    )
    components: list[Any] = [disnake.ui.ActionRow(select)]
    if any(request.id == chosen for request in requests):
        components.append(
            disnake.ui.ActionRow(
                _button(tr("player.requests.accept"), disnake.ButtonStyle.success, ACCEPT, bot_id, chosen),
                _button(tr("player.requests.refuse"), disnake.ButtonStyle.secondary, REFUSE, bot_id, chosen),
            )
        )
    return {"content": note, "embeds": [embed], "components": components}


def notice_payload(tr: Tr, bot_id: int) -> dict[str, Any]:
    button = _button(tr("player.requests.open"), disnake.ButtonStyle.primary, LIST, bot_id)
    return {"content": tr("player.requests.notice"), "components": [button]}


async def sync_notice(player: Any, now: float) -> Optional[float]:
    """O aviso existe só enquanto há pedidos: sai com o último (``clear_messages``), e o próximo pedido manda um novo, que chama a atenção
    do DJ. Entre dois avisos novos passam ``NOTICE_GAP_S``; devolve quanto falta para o que ainda espera por isso, também para
    tentar de novo o que não saiu. Falhar aqui nunca estraga um pedido."""
    book = player.requests
    if book.items and not book.closed and book.notice is None:
        if (left := book.next_notice - now) > 0:
            return left
        book.next_notice = now + NOTICE_GAP_S
        try:
            if (channel := player.text_channel) is not None:
                payload = notice_payload(player.tr, player.bot.user.id)
                book.notice = await channel.send(**payload, allowed_mentions=disnake.AllowedMentions.none())
        except Exception as error:  # noqa: BLE001 - o aviso é cortesia; só o tipo vai ao log
            logger.warning("Aviso de pedidos não enviado (%s)", type(error).__name__)
            return NOTICE_GAP_S
    return None


async def clear_messages(book: Any, now: float) -> Optional[float]:
    """Apaga o aviso sem pedidos e as respostas dos pedidos que acabaram (``tie_answer``). A mensagem que não saiu continua guardada, para não
    nascer outro aviso ao lado dela; devolve quanto falta para tentar de novo, ou ``None`` se não há mais o que tentar."""
    waiting = {request.id for request in book.items}
    ended = [request_id for request_id in book.answers if request_id not in waiting]
    idle = book.notice is not None and (book.closed or not book.items)
    if not ended and not idle:
        book.failed_deletes, book.next_delete = 0, float("-inf")
        return None
    if (left := book.next_delete - now) > 0:
        return left
    last = book.failed_deletes + 1 >= DELETE_TRIES
    kept = False
    if idle:
        if await _delete(book.notice) or last:
            book.notice = None
        else:
            kept = True
    for request_id in ended:
        if await _delete(book.answers[request_id]) or last:
            del book.answers[request_id]
        else:
            kept = True
    book.failed_deletes = book.failed_deletes + 1 if kept else 0
    book.next_delete = now + DELETE_RETRY_S if kept else float("-inf")
    return DELETE_RETRY_S if kept else None


async def _delete(message: Any) -> bool:
    """``True`` se a mensagem não está mais no chat."""
    try:
        await message.delete()
    except disnake.NotFound:
        pass  # alguém já apagou
    except Exception as error:  # noqa: BLE001 - só a limpeza falhou; só o tipo vai ao log
        logger.warning("Mensagem de pedido não apagada (%s)", type(error).__name__)
        return False
    return True

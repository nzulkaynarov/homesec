"""Whether a message reached its chat, remembered for the owner's evening summary."""

import asyncio

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from .. import db as dbmod
from ..services import reach


def no_chat(error: BaseException) -> bool:
    """Telegram refuses a chat the person never opened, and one where the bot is blocked."""
    if isinstance(error, TelegramForbiddenError):
        return True
    return isinstance(error, TelegramBadRequest) and "chat not found" in str(error)


def _mark(chat_id: int, delivered: bool) -> None:
    s = dbmod.session()
    try:
        (reach.reached if delivered else reach.missed)(s, chat_id)
    finally:
        s.close()


async def mark(chat_id: int, delivered: bool) -> None:
    await asyncio.to_thread(_mark, chat_id, delivered)


def _parents_without_chat() -> list[str]:
    s = dbmod.session()
    try:
        return reach.parents_without_chat(s)
    finally:
        s.close()


async def parents_without_chat() -> list[str]:
    return await asyncio.to_thread(_parents_without_chat)

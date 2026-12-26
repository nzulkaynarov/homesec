"""Parents this bot cannot write to.

Telegram lets a bot write only to a person who opened it and pressed Start. A parent linked through
Luna or the panel may never have done that: every alert to them fails and nobody is told. The chats
that refused the last message are kept here, so the owner's evening summary can name them.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Person, kv_get, kv_set

NO_CHAT_KEY = "bot_no_chat:"  # + chat id; "1" while the last message to it was refused
PARENT_ROLES = ("owner", "admin")


def missed(db: Session, chat_id: int) -> None:
    """Telegram refused this chat: the person has not opened the bot, or blocked it."""
    if kv_get(db, f"{NO_CHAT_KEY}{chat_id}") != "1":
        kv_set(db, f"{NO_CHAT_KEY}{chat_id}", "1")


def reached(db: Session, chat_id: int) -> None:
    if kv_get(db, f"{NO_CHAT_KEY}{chat_id}"):
        kv_set(db, f"{NO_CHAT_KEY}{chat_id}", "")


def parents_without_chat(db: Session) -> list[str]:
    """Names of the linked parents whose last message did not get through."""
    parents = db.scalars(
        select(Person)
        .where(Person.telegram_id.is_not(None), Person.bot_role.in_(PARENT_ROLES))
        .order_by(Person.id)
    )
    return [p.name for p in parents if kv_get(db, f"{NO_CHAT_KEY}{p.telegram_id}") == "1"]

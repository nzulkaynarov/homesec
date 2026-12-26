"""A parent who never opened the bot gets nothing; the owner's evening summary says who."""

import asyncio
from datetime import datetime

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from app.bot import delivery, rich
from app.bot import digest as screen
from app.bot import main as bot_main
from app.db import Base, engine, session
from app.models import KVState, Person
from app.services import digest, reach

NOW = datetime(2026, 12, 26, 21, 0)
OWNER, MOM, KID = 100, 200, 300
NO_CHAT = TelegramBadRequest(method=None, message="Bad Request: chat not found")  # type: ignore[arg-type]


@pytest.fixture
def db():
    Base.metadata.create_all(engine)
    s = session()
    for model in (KVState, Person):
        s.query(model).delete()
    s.add_all([
        Person(name="Папа", role="adult", bot_role="admin", telegram_id=OWNER),
        Person(name="Мама", role="adult", bot_role="admin", telegram_id=MOM),
        Person(name="Сын", role="kid", bot_role="kid", telegram_id=KID),
    ])  # fmt: skip
    s.commit()
    yield s
    s.close()


class Bot:
    """Telegram as the bot sees it: it refuses the chats that never opened the bot."""

    def __init__(self, refused: set[int], error: Exception = NO_CHAT):
        self.refused, self.error = refused, error
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id, text, **_):
        if chat_id in self.refused:
            raise self.error
        self.sent.append((chat_id, text))
        return object()

    async def send_rich_message(self, chat_id, rich_message, **_):
        return await self.send_message(chat_id, rich_message.html)


def test_only_parents_whose_last_message_was_refused_are_named(db):
    assert reach.parents_without_chat(db) == []
    reach.missed(db, MOM)
    reach.missed(db, KID)  # children are written to by Luna, not by this bot
    assert reach.parents_without_chat(db) == ["Мама"]
    reach.reached(db, MOM)
    assert reach.parents_without_chat(db) == []


def test_a_refused_chat_and_a_blocked_bot_count_and_other_failures_do_not():
    assert delivery.no_chat(NO_CHAT)
    assert delivery.no_chat(TelegramForbiddenError(method=None, message="bot was blocked"))  # type: ignore[arg-type]
    assert not delivery.no_chat(TelegramBadRequest(method=None, message="can't parse entities"))  # type: ignore[arg-type]
    assert not delivery.no_chat(TimeoutError())


def test_an_alert_remembers_who_it_did_not_reach_and_forgets_once_it_does(db):
    bot = Bot(refused={MOM})
    assert asyncio.run(bot_main._broadcast(bot, {OWNER, MOM}, "Новое устройство")) == 1
    assert reach.parents_without_chat(db) == ["Мама"]
    bot.refused = set()
    assert asyncio.run(bot_main._broadcast(bot, {OWNER, MOM}, "Новое устройство")) == 2
    db.expire_all()
    assert reach.parents_without_chat(db) == []


def test_a_passing_failure_names_nobody(db):
    bot = Bot(refused={MOM}, error=TimeoutError())
    assert asyncio.run(bot_main._broadcast(bot, {OWNER, MOM}, "Новое устройство")) == 1
    assert reach.parents_without_chat(db) == []


def test_the_owners_summary_names_the_parent_the_same_evening(db, monkeypatch):
    monkeypatch.setattr(screen, "facts_now", lambda: digest.Facts(day=NOW))
    monkeypatch.setattr(screen, "_owner_ids", lambda: {OWNER})
    bot = Bot(refused={MOM})
    assert asyncio.run(screen.send(bot, {OWNER, MOM})) == 1
    [(chat, html)] = bot.sent
    assert chat == OWNER
    assert "<b>🟡 Есть что посмотреть: 1</b>" in html
    assert "Сообщения этого бота не доходят: Мама." in html
    assert "нажал «Запустить»" in html


def test_the_other_parent_never_reads_who_is_not_reached():
    facts = digest.Facts(day=NOW, unreached=["Мама"])
    assert "не доходят" not in screen.render(facts)
    assert "<b>🟢 Всё спокойно</b>" in screen.render(facts)


def test_a_missing_chat_is_not_retried_as_plain_text():
    bot = Bot(refused={MOM})
    calls = []
    plain = bot.send_message

    async def counted(chat_id, text, **kw):
        calls.append(chat_id)
        return await plain(chat_id, text, **kw)

    bot.send_message = counted  # type: ignore[method-assign]
    with pytest.raises(TelegramBadRequest):
        asyncio.run(rich.send(bot, MOM, "<p>Сводка</p>"))
    assert calls == [MOM]  # the rich attempt only

"""«🔢 Код для пульта»: a parent sets the wall panel's code on buttons and hears of every use."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from app.bot import access, main, panel_menu, pause_menu
from app.db import Base, engine, session
from app.models import Device, EventLog, KVState, Pause, Person, Rule, log_event
from app.services import panel

CHAT, USER = 300, 7


@pytest.fixture
def db():
    Base.metadata.create_all(engine)
    s = session()
    for model in (EventLog, KVState, Pause, Rule, Device, Person):
        s.query(model).delete()
    s.commit()
    panel_menu._entries.clear()
    yield s
    s.close()


def _press(handler, data: str, user: int = USER) -> tuple[str, list[str]] | None:
    cb = MagicMock(data=data, answer=AsyncMock())
    cb.from_user.id = user
    cb.message = MagicMock(spec=Message, edit_text=AsyncMock())
    cb.message.chat = MagicMock(id=CHAT)
    asyncio.run(handler(cb))
    call = cb.message.edit_text.await_args
    if call is None:
        return None
    return call.args[0], [
        b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row
    ]


def _type(code: str) -> tuple[str, list[str]]:
    shown = None
    for digit in code:
        shown = _press(panel_menu.cb_digit, f"pnk:{digit}")
    assert shown is not None
    return shown


def test_the_pause_screen_leads_to_the_code_once_there_are_children(db):
    _, markup = asyncio.run(pause_menu.overview())
    assert "pnl" not in [b.callback_data for row in markup.inline_keyboard for b in row]
    db.add(Person(name="Аня", role="kid"))
    db.commit()
    _, markup = asyncio.run(pause_menu.overview())
    assert [b.callback_data for b in markup.inline_keyboard[-1]] == ["pnl"]


def test_the_screen_says_whether_a_code_is_set_and_leads_back(db):
    text, buttons = _press(panel_menu.cb_screen, "pnl")
    assert "кода нет" in text and buttons == ["pnn", "pzm"]
    panel.set_code(db, "4821")
    text, buttons = _press(panel_menu.cb_screen, "pnl")
    assert "код задан" in text and buttons == ["pnn", "pnx", "pzm"]


def test_a_code_typed_twice_on_buttons_is_set_and_never_shown(db):
    text, buttons = _press(panel_menu.cb_new, "pnn")
    assert "Новый код" in text and "○ ○ ○ ○" in text
    assert buttons == [f"pnk:{d}" for d in range(1, 10)] + ["pnb", "pnk:0", "pnl"]
    text, _ = _press(panel_menu.cb_digit, "pnk:4")
    assert "● ○ ○ ○" in text and "4" not in text.replace("4 цифр", "")
    text, _ = _press(panel_menu.cb_back, "pnb")
    assert "○ ○ ○ ○" in text
    assert _press(panel_menu.cb_back, "pnb") is None  # nothing left to erase
    text, _ = _type("4821")
    assert "Повторите код" in text and not panel.has_code(db)
    text, buttons = _type("4821")
    assert text.startswith("✅ Код задан") and "4821" not in text and buttons[-1] == "pzm"
    stored = db.get(KVState, panel.KEY)
    db.refresh(stored)
    assert stored.value == panel.key_of("4821")


def test_two_different_tries_start_over_and_set_nothing(db):
    _press(panel_menu.cb_new, "pnn")
    _type("4821")
    text, _ = _type("4822")
    assert "не совпали" in text and "Новый код" in text and not panel.has_code(db)


def test_each_parent_types_their_own_code_and_a_stale_entry_ends(db):
    _press(panel_menu.cb_new, "pnn")
    _press(panel_menu.cb_digit, "pnk:1")
    text, _ = _press(panel_menu.cb_digit, "pnk:9", user=8)  # the other parent never started
    assert "прерван" in text
    panel_menu._entries[(CHAT, USER)].deadline = 0
    text, _ = _press(panel_menu.cb_digit, "pnk:2")
    assert "прерван" in text and (CHAT, USER) not in panel_menu._entries


def test_removing_the_code_closes_the_panel(db):
    panel.set_code(db, "4821")
    text, buttons = _press(panel_menu.cb_remove, "pnx")
    assert text.startswith("Код убран") and buttons == ["pnn", "pzm"]
    assert panel.status(db)["state"] == "no_code"


def test_both_parents_may_set_the_code_and_children_may_not():
    for data in ("pnl", "pnn", "pnk:1", "pnb", "pnx"):
        assert access.check_callback("owner", data).allowed
        assert access.check_callback("admin", data).allowed
        assert not access.check_callback("kid", data).allowed


def test_parents_hear_of_each_panel_action_once_and_only_when_delivered(db, monkeypatch):
    log_event(db, "device_new", "not for this loop")
    log_event(db, panel.ACTION_EVENT, "🖥 С пульта: ⏸ Аня: без интернета до 18:30")
    log_event(db, panel.LOCK_EVENT, "🖥 На пульте 5 раз подряд ввели неверный код.")
    sent: list[str] = []
    delivered = [0, 1, 1]  # Telegram is away for the first round

    async def broadcast(bot, chat_ids, text, keyboard=None):
        sent.append(text)
        return delivered.pop(0)

    async def one_round(*_):
        raise asyncio.CancelledError

    monkeypatch.setattr(main, "_broadcast", broadcast)
    monkeypatch.setattr(main.asyncio, "sleep", one_round)
    for _ in range(3):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(main.panel_loop(MagicMock(), {CHAT}))
    assert sent == [
        "🖥 С пульта: ⏸ Аня: без интернета до 18:30",
        "🖥 С пульта: ⏸ Аня: без интернета до 18:30",
        "🖥 На пульте 5 раз подряд ввели неверный код.",
    ]
    assert panel.untold(db) == []

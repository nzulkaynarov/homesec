"""«🔢 Код для пульта»: the parents' code the wall panel asks for before it pauses a child or
gives time. It is typed on buttons, so the code never stays in the chat as a message."""

import asyncio
import time
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import db as dbmod
from ..services import panel

ENTRY_SECONDS = 300
DIGITS = panel.KEYPAD_DIGITS
Card = tuple[str, InlineKeyboardMarkup]

ABOUT = (
    "🔢 Код для пульта на стене\n\n"
    "С пульта можно поставить ребёнку паузу, добавить время или снять паузу. Перед этим пульт "
    f"спрашивает код из {DIGITS} цифр, чтобы это делали только родители.\n\n"
    "О каждом действии с пульта я напишу сюда. После пяти неверных кодов подряд пульт "
    "закрывается на 15 минут, а бот работает как обычно."
)
HAS_CODE = "Сейчас: код задан ✅"
NO_CODE = "Сейчас: кода нет, с пульта ничего изменить нельзя."
SET = "✅ Код задан. На пульте нажмите на ребёнка в «Дети · интернет» и выберите действие."
MISMATCH = "⚠️ Коды не совпали. Попробуйте ещё раз."
EXPIRED = "Ввод кода прерван. Начните заново."
REMOVED = "Код убран. С пульта теперь ничего изменить нельзя."


class Entry:
    """A code being typed: the first try waits here until the second one repeats it."""

    def __init__(self) -> None:
        self.first: str | None = None
        self.digits = ""
        self.deadline = time.monotonic() + ENTRY_SECONDS


# (chat, user) -> the code being typed. Not a waits table: every keypad press is an inline
# button, and those end the typed waits.
_entries: dict[tuple[int, int], Entry] = {}


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _in_session(work: Any, *args: Any) -> Any:
    session = dbmod.session()
    try:
        return work(session, *args)
    finally:
        session.close()


async def _call(work: Any, *args: Any) -> Any:
    return await asyncio.to_thread(_in_session, work, *args)


async def screen(notice: str = "") -> Card:
    has_code = await _call(panel.has_code)
    rows = [[_button("Сменить код" if has_code else "Задать код", "pnn")]]
    if has_code:
        rows.append([_button("Убрать код", "pnx")])
    rows.append([_button("← Назад", "pzm")])
    prefix = f"{notice}\n\n" if notice else ""
    text = f"{prefix}{ABOUT}\n\n{HAS_CODE if has_code else NO_CODE}"
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def keypad(entry: Entry, notice: str = "") -> Card:
    dots = " ".join("●" if i < len(entry.digits) else "○" for i in range(DIGITS))
    title = "Повторите код" if entry.first is not None else "Новый код для пульта"
    rows = [[_button(str(d), f"pnk:{d}") for d in row] for row in ((1, 2, 3), (4, 5, 6), (7, 8, 9))]
    rows.append([_button("⌫", "pnb"), _button("0", "pnk:0"), _button("✖ Отмена", "pnl")])
    prefix = f"{notice}\n\n" if notice else ""
    return f"{prefix}🔢 {title}\n\n{dots}\n\nНажимайте цифры ниже.", InlineKeyboardMarkup(
        inline_keyboard=rows
    )


def _key(cb: CallbackQuery) -> tuple[int, int] | None:
    return (cb.message.chat.id, cb.from_user.id) if isinstance(cb.message, Message) else None


async def _show(cb: CallbackQuery, card: Card) -> None:
    await cb.answer()
    if isinstance(cb.message, Message):
        await cb.message.edit_text(card[0], reply_markup=card[1])


async def cb_screen(cb: CallbackQuery) -> None:
    key = _key(cb)
    if key is not None:
        _entries.pop(key, None)
    await _show(cb, await screen())


async def cb_new(cb: CallbackQuery) -> None:
    key = _key(cb)
    if key is None:
        return
    _entries[key] = Entry()
    await _show(cb, keypad(_entries[key]))


def _entry(cb: CallbackQuery) -> Entry | None:
    key = _key(cb)
    entry = _entries.get(key) if key is not None else None
    if entry is not None and entry.deadline < time.monotonic():
        _entries.pop(key, None)  # type: ignore[arg-type]
        return None
    return entry


async def cb_digit(cb: CallbackQuery) -> None:
    entry = _entry(cb)
    key = _key(cb)
    if entry is None or key is None:
        await _show(cb, await screen(EXPIRED))
        return
    entry.digits += (cb.data or "")[-1]
    if len(entry.digits) < DIGITS:
        await _show(cb, keypad(entry))
        return
    if entry.first is None:
        entry.first, entry.digits = entry.digits, ""
        await _show(cb, keypad(entry))
        return
    _entries.pop(key, None)
    if entry.first != entry.digits:
        _entries[key] = Entry()
        await _show(cb, keypad(_entries[key], MISMATCH))
        return
    await _call(panel.set_code, entry.digits)
    await _show(cb, await screen(SET))


async def cb_back(cb: CallbackQuery) -> None:
    entry = _entry(cb)
    if entry is None:
        await _show(cb, await screen(EXPIRED))
        return
    if not entry.digits:
        await cb.answer()  # nothing to erase: the card would not change
        return
    entry.digits = entry.digits[:-1]
    await _show(cb, keypad(entry))


async def cb_remove(cb: CallbackQuery) -> None:
    await _call(panel.clear_code)
    await _show(cb, await screen(REMOVED))


def register(router: Router) -> None:
    """Attach to the router that carries the access middleware, before catch-all handlers."""
    router.callback_query.register(cb_screen, F.data == "pnl")
    router.callback_query.register(cb_new, F.data == "pnn")
    router.callback_query.register(cb_digit, F.data.regexp(r"^pnk:\d$"))
    router.callback_query.register(cb_back, F.data == "pnb")
    router.callback_query.register(cb_remove, F.data == "pnx")

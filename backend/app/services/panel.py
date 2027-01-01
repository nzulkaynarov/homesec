"""What a parent does from the wall panel: pause a child, give time, lift a pause.

The panel is a screen in a room and its command reaches the Pi through Home Assistant, so a
command counts only with a proof made from the parents' code. The code is set in the bot. The
panel never sends it: it sends SHA-256 over the code's key, a one-time value the Pi published
and the command itself, so what Home Assistant keeps in its history opens nothing and cannot be
sent again or turned into another command. Five wrong codes in a row close the panel for a
quarter of an hour, and every action and every lock is told to the parents in the bot.

A four-digit code is still a short secret: someone who records the home network can try all
of them against one recorded command. The panel is for the family's room, not a safe."""

import hashlib
import hmac
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import EventLog, Person, kv_get, kv_set, log_event
from . import pauses, time_grants
from .pauses import ALL_KIDS, PauseError, Target
from .time_grants import GrantError

log = logging.getLogger("homesec.panel")

KEY = "panel_code_key"
NONCE = "panel_nonce"
WRONG = "panel_wrong_codes"
LOCKED_UNTIL = "panel_locked_until"
LAST_REPLY = "panel_last_reply"
TOLD = "panel_told_event"

CODE_DIGITS = (4, 8)
KEYPAD_DIGITS = 4  # what the bot's and the panel's keypads take
MAX_WRONG = 5
LOCK = timedelta(minutes=15)
PAUSE_MINUTES = (15, 30, 60, 120)
GIVE_MINUTES = (15, 30, 60)
MORNING = 0  # "minutes" of a pause that lasts until the child's morning
ACTION_EVENT = "panel_action"
LOCK_EVENT = "panel_locked"
TOLD_KINDS = (ACTION_EVENT, LOCK_EVENT)

NO_CODE = "Код для пульта не задан. Задайте его в боте HomeSec: «⏸ Пауза» → «Код для пульта»."
WRONG_CODE = "Неверный код. Осталось попыток: {left}."
LOCKED = "Слишком много неверных кодов. Пульт откроется в {until:%H:%M}, а бот работает и сейчас."
STALE = "Не получилось, попробуйте ещё раз."
UNKNOWN = "Пульт прислал непонятную команду."


class CodeError(ValueError):
    """The text is safe to show to a parent."""


@dataclass(frozen=True)
class Command:
    id: str
    action: str  # "pause" | "resume" | "give"
    person: int  # 0 = all children
    minutes: int

    def signed(self) -> str:
        return f"{self.id}:{self.action}:{self.person}:{self.minutes}"


@dataclass(frozen=True)
class Reply:
    id: str
    ok: bool
    text: str

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ok": self.ok, "text": self.text}


def key_of(code: str) -> str:
    """What the Pi keeps instead of the code, and what the panel derives from typed digits."""
    return hashlib.sha256(f"homesec-panel:{code}".encode()).hexdigest()


def proof_of(key: str, nonce: str, command: Command) -> str:
    return hashlib.sha256(f"{key}:{nonce}:{command.signed()}".encode()).hexdigest()


def has_code(db: Session) -> bool:
    return bool(kv_get(db, KEY))


def set_code(db: Session, code: str) -> None:
    low, high = CODE_DIGITS
    if not code.isdigit() or not low <= len(code) <= high:
        raise CodeError(f"Код — это от {low} до {high} цифр.")
    kv_set(db, KEY, key_of(code))
    kv_set(db, WRONG, "0")
    kv_set(db, LOCKED_UNTIL, "")
    _new_nonce(db)


def clear_code(db: Session) -> None:
    kv_set(db, KEY, "")
    kv_set(db, WRONG, "0")
    kv_set(db, LOCKED_UNTIL, "")


def _new_nonce(db: Session) -> str:
    nonce = secrets.token_hex(8)
    kv_set(db, NONCE, nonce)
    return nonce


def _locked_until(db: Session, now: datetime) -> datetime | None:
    raw = kv_get(db, LOCKED_UNTIL)
    if not raw:
        return None
    until = datetime.fromisoformat(raw)
    return until if until > now else None


def status(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """What the panel needs before it asks for the code."""
    now = now or datetime.now()
    if not has_code(db):
        return {"state": "no_code", "nonce": None, "locked_until": None}
    locked = _locked_until(db, now)
    if locked is not None:
        return {"state": "locked", "nonce": None, "locked_until": f"{locked:%H:%M}"}
    return {"state": "ready", "nonce": kv_get(db, NONCE) or _new_nonce(db), "locked_until": None}


def untold(db: Session) -> list[tuple[int, str]]:
    """Panel actions and locks the parents have not been told about yet: (event id, text)."""
    last = int(kv_get(db, TOLD, "0") or 0)
    rows = db.scalars(
        select(EventLog)
        .where(EventLog.id > last, EventLog.kind.in_(TOLD_KINDS))
        .order_by(EventLog.id)
    )
    return [(row.id, row.message) for row in rows]


def mark_told(db: Session, event_id: int) -> None:
    kv_set(db, TOLD, str(event_id))


def last_reply(db: Session) -> dict[str, Any]:
    raw = kv_get(db, LAST_REPLY)
    return json.loads(raw) if raw else {"id": "", "ok": False, "text": ""}


def _parse(payload: str) -> tuple[Command, str, str] | None:
    try:
        data = json.loads(payload)
        command = Command(
            id=str(data["id"])[:40],
            action=str(data["action"]),
            person=int(data["person"]),
            minutes=int(data.get("minutes", 0)),
        )
        proof = str(data["proof"])
        nonce = str(data["nonce"])
    except (ValueError, KeyError, TypeError):
        return None
    if not command.id or command.action not in ("pause", "resume", "give") or command.person < 0:
        return None
    return command, nonce, proof


def _kid(db: Session, person_id: int) -> Person:
    person = db.get(Person, person_id)
    if person is None or person.role != "kid":
        raise LookupError(person_id)
    return person


def _run(db: Session, command: Command, now: datetime) -> str:
    """Do what the parents' bot would do for the same choice; returns its words."""
    everyone = command.person == 0
    target = ALL_KIDS if everyone else Target("person", _kid(db, command.person).id)
    if command.action == "resume":
        return pauses.resume(db, target, now)
    if command.action == "pause":
        if command.minutes == MORNING:
            until = pauses.morning(db, target, now)
        elif command.minutes in PAUSE_MINUTES:
            until = now + timedelta(minutes=command.minutes)
        else:
            raise PauseError("На пульте такого времени нет.")
        return pauses.pause(db, target, until, now, reason="пульт")
    if everyone or command.minutes not in GIVE_MINUTES:
        raise GrantError("На пульте такого времени нет.")
    person = _kid(db, command.person)
    granted = time_grants.give(db, person.id, command.minutes, "с пульта", now)
    return f"⏳ {person.name}: {granted.text}"


def _refuse_wrong(db: Session, now: datetime) -> str:
    wrong = int(kv_get(db, WRONG, "0") or 0) + 1
    if wrong < MAX_WRONG:
        kv_set(db, WRONG, str(wrong))
        return WRONG_CODE.format(left=MAX_WRONG - wrong)
    until = now + LOCK
    kv_set(db, WRONG, "0")
    kv_set(db, LOCKED_UNTIL, until.isoformat())
    log_event(
        db, LOCK_EVENT,
        f"🖥 На пульте {MAX_WRONG} раз подряд ввели неверный код. "
        f"Действия с пульта закрыты до {until:%H:%M}; в боте всё работает.",
    )
    return LOCKED.format(until=until)


def handle(db: Session, payload: str, now: datetime | None = None) -> Reply | None:
    """One command from the panel: check the proof, act, and keep the answer for the panel.
    None when the message is not a command at all."""
    now = now or datetime.now()
    parsed = _parse(payload)
    if parsed is None:
        log.warning("panel sent something that is not a command")
        return None
    command, nonce, proof = parsed
    reply = _answer(db, command, nonce, proof, now)
    kv_set(db, LAST_REPLY, json.dumps(reply.as_dict(), ensure_ascii=False))
    return reply


def _answer(db: Session, command: Command, nonce: str, proof: str, now: datetime) -> Reply:
    key = kv_get(db, KEY)
    if not key:
        return Reply(command.id, False, NO_CODE)
    locked = _locked_until(db, now)
    if locked is not None:
        return Reply(command.id, False, LOCKED.format(until=locked))
    current = kv_get(db, NONCE)
    if not current or not hmac.compare_digest(nonce, current):
        # Made for an older value: a late or repeated message, not a guess at the code.
        return Reply(command.id, False, STALE)
    _new_nonce(db)  # one value, one attempt: a recorded command cannot be sent again
    if not hmac.compare_digest(proof, proof_of(key, current, command)):
        return Reply(command.id, False, _refuse_wrong(db, now))
    kv_set(db, WRONG, "0")
    try:
        text = _run(db, command, now)
    except LookupError:
        return Reply(command.id, False, UNKNOWN)
    except (PauseError, GrantError) as exc:
        return Reply(command.id, False, str(exc))
    log_event(db, ACTION_EVENT, f"🖥 С пульта: {text}")
    return Reply(command.id, True, text)

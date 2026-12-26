"""The wall panel acts for a parent only with a proof made from the parents' code."""

import json
from datetime import datetime, timedelta

import pytest

from app.db import Base, engine, session
from app.models import Device, EventLog, KVState, Pause, Person, Rule
from app.services import panel, time_grants
from app.services.panel import Command

NOW = datetime(2026, 12, 27, 18, 0)
CODE = "4821"


@pytest.fixture
def db():
    Base.metadata.create_all(engine)
    s = session()
    for model in (EventLog, KVState, Pause, Rule, Device, Person):
        s.query(model).delete()
    s.commit()
    yield s
    s.close()


@pytest.fixture
def kid(db):
    person = Person(name="Аня", role="kid")
    db.add(person)
    db.commit()
    return person


def message(db, action, person, minutes=0, code=CODE, command_id="c1", nonce=None):
    """What the panel sends after the parent typed `code`."""
    command = Command(command_id, action, person, minutes)
    nonce = nonce or panel.status(db, NOW)["nonce"] or "none"
    proof = panel.proof_of(panel.key_of(code), nonce, command)
    return json.dumps({"id": command_id, "action": action, "person": person, "minutes": minutes,
                       "nonce": nonce, "proof": proof})


def events(db, kind):
    return [e.message for e in db.query(EventLog).filter(EventLog.kind == kind)]


def test_without_a_code_the_panel_is_told_where_to_set_one(db, kid):
    assert panel.status(db, NOW)["state"] == "no_code"
    reply = panel.handle(db, message(db, "pause", kid.id, 30), NOW)
    assert reply is not None and not reply.ok and "в боте HomeSec" in reply.text
    assert db.query(Pause).count() == 0


def test_the_code_is_digits_only_and_is_not_kept_itself(db):
    for bad in ("12", "abcd", "123456789", ""):
        with pytest.raises(panel.CodeError):
            panel.set_code(db, bad)
    panel.set_code(db, CODE)
    stored = [row.value for row in db.query(KVState)]
    assert panel.has_code(db) and CODE not in stored
    panel.clear_code(db)
    assert panel.status(db, NOW)["state"] == "no_code"


def test_the_right_code_pauses_the_child_and_tells_the_parents(db, kid):
    panel.set_code(db, CODE)
    reply = panel.handle(db, message(db, "pause", kid.id, 30), NOW)
    assert reply == panel.Reply("c1", True, "⏸ Аня: без интернета до 18:30")
    pause = db.query(Pause).one()
    assert (pause.target_type, pause.target, pause.reason) == ("person", str(kid.id), "пульт")
    assert events(db, panel.ACTION_EVENT) == ["🖥 С пульта: ⏸ Аня: без интернета до 18:30"]
    assert panel.last_reply(db) == {"id": "c1", "ok": True, "text": reply.text}


def test_a_pause_until_morning_all_children_and_lifting_it(db, kid):
    db.add(Person(name="Тимур", role="kid"))
    db.commit()
    panel.set_code(db, CODE)
    reply = panel.handle(db, message(db, "pause", 0, panel.MORNING), NOW)
    assert reply.ok and db.query(Pause).count() == 2
    until = db.query(Pause).first().until
    assert until > NOW + timedelta(hours=6)
    lifted = panel.handle(db, message(db, "resume", 0, command_id="c2"), NOW)
    assert lifted.ok and db.query(Pause).count() == 0


def test_more_time_goes_through_the_same_grant_as_the_bot(db, kid, monkeypatch):
    seen = {}

    def give(db, person_id, minutes, comment, now=None):
        seen.update(person=person_id, minutes=minutes, comment=comment)
        return time_grants.Granted("добавлено 30 мин к лимиту «Интернет целиком»", 30)

    monkeypatch.setattr(time_grants, "give", give)
    panel.set_code(db, CODE)
    reply = panel.handle(db, message(db, "give", kid.id, 30), NOW)
    assert reply.ok and reply.text == "⏳ Аня: добавлено 30 мин к лимиту «Интернет целиком»"
    assert seen == {"person": kid.id, "minutes": 30, "comment": "с пульта"}


def test_a_wrong_code_changes_nothing_and_five_close_the_panel(db, kid):
    panel.set_code(db, CODE)
    for attempt in range(1, panel.MAX_WRONG):
        reply = panel.handle(db, message(db, "pause", kid.id, 30, code="0000"), NOW)
        assert not reply.ok and reply.text == f"Неверный код. Осталось попыток: {5 - attempt}."
    reply = panel.handle(db, message(db, "pause", kid.id, 30, code="0000"), NOW)
    assert "Пульт откроется в 18:15" in reply.text and db.query(Pause).count() == 0
    assert panel.status(db, NOW) == {"state": "locked", "nonce": None, "locked_until": "18:15"}
    assert len(events(db, panel.LOCK_EVENT)) == 1
    # Closed even for the right code, open again a quarter of an hour later.
    nonce = db.get(KVState, panel.NONCE).value
    closed = panel.handle(db, message(db, "pause", kid.id, 30, nonce=nonce), NOW)
    assert not closed.ok and db.query(Pause).count() == 0
    later = NOW + panel.LOCK + timedelta(minutes=1)
    assert panel.status(db, later)["state"] == "ready"
    assert panel.handle(db, message(db, "pause", kid.id, 30, nonce=nonce), later).ok


def test_a_right_code_forgives_earlier_slips(db, kid):
    panel.set_code(db, CODE)
    for _ in range(panel.MAX_WRONG - 1):
        panel.handle(db, message(db, "pause", kid.id, 30, code="0000"), NOW)
    assert panel.handle(db, message(db, "pause", kid.id, 30), NOW).ok
    reply = panel.handle(db, message(db, "pause", kid.id, 30, code="0000"), NOW)
    assert reply.text == "Неверный код. Осталось попыток: 4."


def test_a_recorded_command_cannot_be_sent_again_or_changed(db, kid):
    panel.set_code(db, CODE)
    recorded = message(db, "give", kid.id, 15)
    first = panel.handle(db, message(db, "pause", kid.id, 15), NOW)
    assert first.ok
    again = panel.handle(db, recorded, NOW)  # made for the value the first command used up
    assert not again.ok and again.text == panel.STALE
    # A late message is not a guess: it does not count towards closing the panel.
    for _ in range(panel.MAX_WRONG + 1):
        panel.handle(db, recorded, NOW)
    assert panel.status(db, NOW)["state"] == "ready"
    # The proof covers the command: the same proof with other minutes is a wrong code.
    forged = json.loads(message(db, "pause", kid.id, 15))
    forged["minutes"] = 120
    assert "Неверный код" in panel.handle(db, json.dumps(forged), NOW).text


def test_only_children_and_only_the_panels_choices(db, kid):
    adult = Person(name="Папа", role="owner")
    db.add(adult)
    db.commit()
    panel.set_code(db, CODE)
    assert panel.handle(db, message(db, "pause", adult.id, 30), NOW).text == panel.UNKNOWN
    assert not panel.handle(db, message(db, "pause", kid.id, 7), NOW).ok
    assert not panel.handle(db, message(db, "give", 0, 30), NOW).ok
    assert not panel.handle(db, message(db, "give", kid.id, 600), NOW).ok
    assert db.query(Pause).count() == 0 and events(db, panel.ACTION_EVENT) == []
    reboot = json.dumps({"id": "x", "action": "reboot", "person": 1, "nonce": "", "proof": ""})
    for junk in ("", "{}", "[1]", reboot):
        assert panel.handle(db, junk, NOW) is None

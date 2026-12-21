"""The read-only picture of the family's internet that Home Assistant gets over MQTT."""

import json
from datetime import datetime

import pytest

from app.db import Base, engine, session
from app.models import Device, KVState, Pause, Person, Rule
from app.services import ha_mqtt, house_rules, quota

NOW = datetime(2026, 12, 21, 18, 0)


@pytest.fixture
def db():
    Base.metadata.create_all(engine)
    s = session()
    for model in (KVState, Pause, Rule, Device, Person):
        s.query(model).delete()
    s.commit()
    yield s
    s.close()


@pytest.fixture
def kid(db):
    person = Person(name="Аня", role="kid")
    db.add(person)
    db.commit()
    phone = Device(name="Телефон Ани", mac="AA:BB:CC:DD:EE:11", ip="192.168.88.60")
    phone.person_id = person.id
    db.add(phone)
    db.commit()
    return person


class Recorder:
    def __init__(self) -> None:
        self.sent: dict[str, str] = {}

    def publish(self, topic: str, payload: str, retain: bool) -> None:
        assert retain
        self.sent[topic] = payload


def limits(monkeypatch, used: int, limit: int = 120) -> None:
    rows = [{"category": "internet", "label": "Интернет целиком", "used": used, "limit": limit}]
    monkeypatch.setattr(quota, "progress", lambda db, devices, now=None: {devices[0].id: rows})


def test_a_child_with_no_rules_has_the_internet_on(db, kid):
    assert ha_mqtt.kid_state(db, kid, NOW)["state"] == "Работает"


def test_minutes_left_and_a_used_up_limit_are_said_plainly(db, kid, monkeypatch):
    limits(monkeypatch, used=90)
    state = ha_mqtt.kid_state(db, kid, NOW)
    assert state["state"] == "Работает, осталось 30 мин" and state["minutes_left"] == 30
    limits(monkeypatch, used=130)
    state = ha_mqtt.kid_state(db, kid, NOW)
    assert state["state"] == "Лимит исчерпан" and state["limits_used_up"] == ["Интернет целиком"]


def test_bedtime_comes_before_a_pause_and_an_open_window_before_the_pause(db, kid, monkeypatch):
    def restriction(kind, until, open_until=None):
        found = {"kind": kind, "until": until, "pause_until": None, "open_until": open_until}
        monkeypatch.setattr(house_rules, "restriction", lambda db, pid, now=None: found)

    restriction("bedtime", datetime(2026, 12, 22, 7, 0))
    assert ha_mqtt.kid_state(db, kid, NOW)["state"] == "Отбой до 07:00"
    restriction("pause", datetime(2026, 12, 21, 19, 30))
    assert ha_mqtt.kid_state(db, kid, NOW)["state"] == "Пауза до 19:30"
    restriction("pause", datetime(2026, 12, 21, 19, 30), datetime(2026, 12, 21, 18, 20))
    assert ha_mqtt.kid_state(db, kid, NOW)["state"] == "Открыто до 18:20"


def test_a_child_without_a_device_is_not_reported_as_online(db):
    person = Person(name="Тимур", role="kid")
    db.add(person)
    db.commit()
    assert ha_mqtt.kid_state(db, person, NOW)["state"] == "Нет устройств"


def test_only_children_get_a_sensor_and_unowned_devices_are_counted(db, kid):
    db.add(Person(name="Мама", role="adult"))
    db.add(Device(name="Новый", mac="AA:BB:CC:DD:EE:99", ip="192.168.88.70"))
    db.commit()
    sensors = ha_mqtt.snapshot(db, NOW)
    assert set(sensors) == {f"person_{kid.id}_internet", "unowned_devices"}
    assert sensors[f"person_{kid.id}_internet"]["name"] == "Интернет: Аня"
    assert sensors["unowned_devices"]["state"] == "1"


def test_publish_sends_discovery_state_and_attributes_and_takes_back_the_gone(db, kid):
    sent = Recorder()
    assert ha_mqtt.publish(db, sent, NOW) == 2
    object_id = f"person_{kid.id}_internet"
    config = json.loads(sent.sent[f"homeassistant/sensor/homesec/{object_id}/config"])
    assert config["unique_id"] == f"homesec_{object_id}"
    assert config["availability_topic"] == "homesec/status"
    assert config["state_topic"] == f"homesec/{object_id}/state"
    assert sent.sent[f"homesec/{object_id}/state"] == "Работает"
    assert json.loads(sent.sent[f"homesec/{object_id}/attributes"])["devices"] == 1

    db.delete(kid)
    db.commit()
    again = Recorder()
    ha_mqtt.publish(db, again, NOW)
    assert again.sent[f"homeassistant/sensor/homesec/{object_id}/config"] == ""  # removed in HA


def test_the_bridge_skips_a_minute_while_the_broker_is_away(db, kid):
    class Offline:
        def is_connected(self) -> bool:
            return False

        def publish(self, *args, **kwargs) -> None:
            raise AssertionError("nothing is sent to a broker that is away")

    bridge = ha_mqtt.Bridge()
    bridge._client = Offline()
    bridge.tick(db)

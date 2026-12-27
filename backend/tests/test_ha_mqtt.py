"""The read-only picture of the family's internet that Home Assistant gets over MQTT."""

import json
from datetime import datetime, timedelta

import pytest

from app.db import Base, engine, session
from app.models import Device, HostSample, KVState, Pause, Person, Rule
from app.services import ha_mqtt, hosts, house_rules, mikrotik, panel, quota

NOW = datetime(2026, 12, 21, 18, 0)


@pytest.fixture
def db():
    Base.metadata.create_all(engine)
    s = session()
    for model in (HostSample, KVState, Pause, Rule, Device, Person):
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
    assert state["minutes_limit"] == 120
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
    people = {key for key in sensors if key.startswith("person_")}
    assert people == {f"person_{kid.id}_internet"}
    assert {"unowned_devices", "devices_online", "attention", "pc_cpu_load"} <= set(sensors)
    assert sensors[f"person_{kid.id}_internet"]["name"] == "Интернет: Аня"
    assert sensors["unowned_devices"]["state"] == "1"


def test_publish_sends_discovery_state_and_attributes_and_takes_back_the_gone(db, kid):
    sent = Recorder()
    assert ha_mqtt.publish(db, sent, NOW) == len(ha_mqtt.snapshot(db, NOW))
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


PC_SAMPLE = {
    "cpu_busy_pct": 2.0,
    "cpu_max_c": 40.0,
    "mem_avail_mb": 19988,
    "swap_used_mb": 8191,
    "top_process": "python 5.8%",
    "disks": {"/": 66.3, "/data": 46.1},
    "services_down": [],
    "backup_age_h": {"luna": 17.6, "homesec": 17.8},
    "oom_kills": 40,
    "oom_last": "node 0.6 GB",
    "boot": {"started": "2026-12-09T00:09:47"},
}


def test_server_and_pi_readings_become_sensors_with_units(db):
    hosts.record(db, hosts.PC, PC_SAMPLE, NOW - timedelta(minutes=1))
    hosts.record(db, hosts.PI, {"cpu_c": 61.2, "mem_avail_mb": 302, "disks": {"/": 37.2}}, NOW)
    sensors = ha_mqtt.health(db, NOW)
    assert sensors["pc_cpu_load"]["state"] == "2.0"
    assert sensors["pc_memory_free"]["state"] == "19.5"
    assert sensors["pc_memory_free"]["unit_of_measurement"] == "GB"
    assert sensors["pc_disk_root_free"]["state"] == "66.0"
    assert sensors["pc_backup_age"]["state"] == "17.8"
    assert sensors["pc_services_down"]["state"] == "0"
    assert sensors["pc_memory_kills"]["attributes"]["since"] == "2026-12-09T00:09:47"
    assert sensors["pi_cpu_temp"]["state"] == "61.2"
    assert sensors["pi_memory_free"]["state"] == "302.0"
    config = ha_mqtt._config("pc_cpu_temp", sensors["pc_cpu_temp"])
    assert config["unit_of_measurement"] == "°C" and config["device_class"] == "temperature"


def test_a_silent_server_shows_unknown_readings_not_old_ones(db):
    hosts.record(db, hosts.PC, PC_SAMPLE, NOW - timedelta(minutes=30))
    sensors = ha_mqtt.health(db, NOW)
    assert sensors["pc_cpu_load"]["state"] == "None"
    assert sensors["pc_services_down"]["state"] == "None"
    assert sensors["pi_cpu_temp"]["state"] == "None"
    items = ha_mqtt.attention(db, NOW)["attributes"]["items"]
    assert items == [{"key": "pc:silent", "text": "Сервер Луны молчит с 17:30."}]


def test_attention_lists_only_what_the_owner_was_warned_about_and_still_holds(db):
    hosts.record(db, hosts.PC, {**PC_SAMPLE, "services_down": ["litellm"]}, NOW)
    assert ha_mqtt.attention(db, NOW)["state"] == "0"
    db.add(KVState(key=hosts.ALERT_KEY + "pc:service:litellm", value="1"))
    db.add(KVState(key=hosts.ALERT_KEY + "pc:cpu", value="1"))  # cleared since, not shown
    db.commit()
    found = ha_mqtt.attention(db, NOW)
    assert found["state"] == "1"
    (item,) = found["attributes"]["items"]
    assert item["key"] == "pc:service:litellm"
    assert item["text"].startswith("На ПК не работает")


def test_devices_online_are_counted_by_what_homesec_sees(db, kid):
    tv = Device(name="Телевизор", mac="AA:BB:CC:DD:EE:22", ip="192.168.88.61", kind="shared")
    tv.last_seen = NOW - timedelta(days=1)
    db.add(tv)
    db.query(Device).filter(Device.kind == "personal").update({"last_seen": NOW})
    db.commit()
    sensor = ha_mqtt.network(db, NOW)
    assert sensor["state"] == "1"
    assert sensor["attributes"] == {"known": 2, "by_kind": {"personal": 1, "shared": 1}}


def test_the_household_lists_people_with_their_devices_and_the_rest_by_kind(db, kid):
    mum = Person(name="Вера", role="adult")
    guest = Person(name="Гость без устройств", role="guest")
    db.add_all([mum, guest])
    db.commit()
    seen = NOW - timedelta(days=1, minutes=3)
    rows = [
        Device(name="Телефон Веры", mac="AA:BB:CC:DD:EE:21", person_id=mum.id, last_seen=NOW),
        Device(name="Ноутбук Веры", mac="AA:BB:CC:DD:EE:22", person_id=mum.id, last_seen=seen),
        Device(name="Телевизор", mac="AA:BB:CC:DD:EE:23", kind="shared", last_seen=NOW),
        Device(name="Камера", mac="AA:BB:CC:DD:EE:24", kind="iot", last_seen=NOW),
        Device(name="Роутер", mac="AA:BB:CC:DD:EE:25", kind="infra", last_seen=NOW),
        Device(name="", hostname="", mac="AA:BB:CC:DD:EE:26"),
        Device(name="AA:BB:CC:DD:EE:27", hostname="", mac="AA:BB:CC:DD:EE:27"),
        Device(name="AA:BB:CC:DD:EE:28", hostname="Xiaomi-Box", mac="AA:BB:CC:DD:EE:28"),
    ]
    db.add_all(rows)
    db.commit()
    sensor = ha_mqtt.household(db, NOW)
    groups = sensor["attributes"]["groups"]
    assert sensor["state"] == "1"
    assert [g["title"] for g in groups] == [
        "Вера", "Аня", "Общие", "Дом и сеть", "Без владельца"]
    assert groups[0] == {"key": f"p{mum.id}", "title": "Вера", "role": "adult", "online": 1,
                         "devices": [
                             {"name": "Телефон Веры", "online": True, "seen": None},
                             {"name": "Ноутбук Веры", "online": False,
                              "seen": "2026-12-20T17:57"}]}
    assert groups[1]["online"] == 0 and groups[1]["role"] == "kid"
    assert groups[1]["devices"] == [{"name": "Телефон Ани", "online": False, "seen": None}]
    assert [d["name"] for d in groups[3]["devices"]] == ["Камера", "Роутер"]
    unowned = sorted(d["name"] for d in groups[4]["devices"])
    assert unowned == ["Xiaomi-Box", "Без имени", "Без имени"]
    assert "AA:BB" not in json.dumps(sensor, ensure_ascii=False)
    assert "192.168" not in json.dumps(sensor, ensure_ascii=False)


def test_the_household_list_does_not_change_while_nobody_comes_or_goes(db, kid):
    db.query(Device).update({"last_seen": NOW})
    db.commit()
    first = ha_mqtt.household(db, NOW)
    db.query(Device).update({"last_seen": NOW + timedelta(minutes=5)})
    db.commit()
    assert ha_mqtt.household(db, NOW + timedelta(minutes=5)) == first
    assert first["state"] == "1" and "household" in ha_mqtt.snapshot(db, NOW)


ROUTER = {
    "version": "7.23.2",
    "board": "hAP ac^2",
    "uptime_s": 2 * 86400 + 3600 + 30,
    "cpu_load": 3,
    "memory_free": 51400704,
    "memory_total": 134217728,
    "flash_free": 909312,
    "flash_total": 16777216,
    "wan": "ether1",
    "wan_up": True,
    "rx_bytes": 587553760296,
    "tx_bytes": 55843483976,
    "rx_bps": 10102648,
    "tx_bps": 252376,
    "connections": 301,
}


def test_router_figures_become_sensors_with_units():
    sensors = ha_mqtt.router(ROUTER, NOW)
    assert sensors["router_download"]["state"] == "10.1"
    assert sensors["router_download"]["unit_of_measurement"] == "Mbit/s"
    assert sensors["router_upload"]["state"] == "0.3"
    assert sensors["router_received"]["state"] == "587.554"
    assert sensors["router_received"]["state_class"] == "total_increasing"
    assert sensors["router_received"]["attributes"] == {"interface": "ether1", "link": True}
    assert sensors["router_connections"]["state"] == "301.0"
    assert "unit_of_measurement" not in sensors["router_connections"]
    assert sensors["router_cpu_load"]["state"] == "3.0"
    assert sensors["router_memory_free"]["state"] == "49.0"
    assert sensors["router_flash_free"]["state"] == "0.87"
    started = datetime.fromisoformat(sensors["router_started"]["state"]).replace(tzinfo=None)
    assert started == (NOW - timedelta(days=2, hours=1, seconds=30)).replace(second=0)
    assert sensors["router_started"]["attributes"]["version"] == "7.23.2"


def test_an_unreachable_router_shows_unknown_readings():
    sensors = ha_mqtt.router(None, NOW)
    assert {s["state"] for s in sensors.values()} == {"None"}


def test_router_uptime_is_read_in_seconds():
    assert mikrotik.uptime_seconds("1w6d8h9m8s") == 604800 + 6 * 86400 + 8 * 3600 + 9 * 60 + 8
    assert mikrotik.uptime_seconds("45s") == 45
    assert mikrotik.uptime_seconds("") is None


class FakeApi:
    """Answers the read-only RouterOS paths router_stats asks for."""

    def __init__(self, members):
        self.members = members
        self.calls = []

    def path(self, *parts):
        rows = {
            ("system", "resource"): [{"version": "7.23.2 (stable)", "uptime": "1h", "cpu-load": 1}],
            ("interface", "list", "member"): self.members,
            ("ip", "route"): [
                {"dst-address": "0.0.0.0/0", "active": True, "immediate-gw": "192.168.0.1%ether1"}
            ],
            ("interface",): [{"name": "ether1", "running": True, "rx-byte": 10, "tx-byte": 5}],
            ("ip", "firewall", "connection", "tracking"): [{"total-entries": 7}],
        }
        return iter(rows[parts])

    def __call__(self, command, **kw):
        self.calls.append((command, kw))
        return iter([{"rx-bits-per-second": 8, "tx-bits-per-second": 2}])


@pytest.mark.parametrize(
    "members",
    [[{"list": "LAN", "interface": "bridge"}, {"list": "WAN", "interface": "ether1"}], []],
)
def test_router_stats_find_the_internet_port_by_list_or_default_route(members):
    api = FakeApi(members)
    stats = mikrotik.router_stats(api)
    assert stats["wan"] == "ether1" and stats["wan_up"] is True
    assert (stats["rx_bytes"], stats["rx_bps"], stats["connections"]) == (10, 8, 7)
    assert stats["version"] == "7.23.2" and stats["uptime_s"] == 3600
    assert api.calls == [("/interface/monitor-traffic", {"interface": "ether1", "once": True})]


def test_a_panel_command_is_answered_at_once_with_the_next_one_time_value(db, kid):
    panel.set_code(db, "4821")
    before = ha_mqtt.panel_sensors(db, NOW)["panel_control"]
    assert before["state"] == "ready" and before["attributes"]["pause_minutes"] == [15, 30, 60, 120]
    nonce = before["attributes"]["nonce"]
    command = panel.Command("c7", "pause", kid.id, 30)
    payload = json.dumps({"id": "c7", "action": "pause", "person": kid.id, "minutes": 30,
                          "nonce": nonce,
                          "proof": panel.proof_of(panel.key_of("4821"), nonce, command)})
    order: list[str] = []

    class Ordered(Recorder):
        def publish(self, topic: str, payload: str, retain: bool) -> None:
            order.append(topic)
            super().publish(topic, payload, retain)

    client = Ordered()
    assert ha_mqtt.answer_panel(db, client, payload.encode(), NOW)
    assert client.sent["homesec/panel_reply/state"] == "c7"
    reply = json.loads(client.sent["homesec/panel_reply/attributes"])
    assert reply == {"id": "c7", "ok": True, "text": "⏸ Аня: без интернета до 18:30"}
    assert order.index("homesec/panel_reply/attributes") < order.index("homesec/panel_reply/state")
    assert json.loads(client.sent["homesec/panel_control/attributes"])["nonce"] != nonce
    assert db.query(Pause).count() == 1


def test_what_is_not_a_command_gets_no_answer(db):
    client = Recorder()
    assert not ha_mqtt.answer_panel(db, client, b"hello", NOW)
    assert not ha_mqtt.answer_panel(db, client, b"x" * 5000, NOW)
    assert client.sent == {}
    assert ha_mqtt.panel_sensors(db, NOW)["panel_reply"]["state"] == "none"


def test_the_bridge_listens_only_to_fresh_panel_commands(db, monkeypatch):
    seen: list[bytes] = []
    monkeypatch.setattr(ha_mqtt, "answer_panel", lambda s, c, payload: seen.append(payload))

    class Message:
        def __init__(self, topic: str, retain: bool) -> None:
            self.topic, self.retain, self.payload = topic, retain, b"{}"

    bridge = ha_mqtt.Bridge()
    bridge._on_message(None, None, Message("homesec/other", False))
    bridge._on_message(None, None, Message(ha_mqtt.PANEL_COMMANDS, True))
    assert seen == []
    bridge._on_message(None, None, Message(ha_mqtt.PANEL_COMMANDS, False))
    assert seen == [b"{}"]

    class Client:
        def __init__(self) -> None:
            self.subscribed: list[str] = []

        def publish(self, *args, **kwargs) -> None:
            pass

        def subscribe(self, topic: str, qos: int) -> None:
            self.subscribed.append(topic)

    client = Client()
    bridge._on_connect(client, None, None, 0, None)
    assert client.subscribed == [ha_mqtt.PANEL_COMMANDS]

"""The picture of the home for Home Assistant, published over MQTT.

The Pi stays the only one that decides; Home Assistant shows, and passes on what a parent asks
for on the wall panel: one topic is listened to, and services.panel acts on a message there only
with a proof made from the parents' code. Each child gets a sensor
«Интернет: <имя>» (on, bedtime, pause, limit used up); the network gets counts of devices
online and unclaimed, and a list of who is on the home network with which devices; the Luna
server (PC), the Pi and the router get their health readings,
the internet port its speed and traffic; and one
sensor lists what HomeSec has warned the owner about and not yet seen cleared, so the wall
panel and the bot never disagree. Entities appear in Home Assistant by MQTT discovery and
turn unavailable when this process stops (the broker publishes the last will).
Off unless HS_MQTT_HOST is set."""

import json
import logging
import re
import threading
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import db as dbmod
from ..config import settings
from ..models import Device, Person, kv_get, kv_set
from . import device_owners, hosts, house_rules, mikrotik, panel, quota

log = logging.getLogger("homesec.ha_mqtt")

DISCOVERY_PREFIX = "homeassistant"
BASE = "homesec"
AVAILABILITY = f"{BASE}/status"
PUBLISHED_KEY = "ha_mqtt_published"
PANEL_COMMANDS = f"{BASE}/panel/command"
MAX_COMMAND_BYTES = 600
# The family first on the panel's lists, then whoever else has a device at home.
HOUSEHOLD_ROLES = ("adult", "kid")
THINGS = "things"
HOUSEHOLD_SECTIONS = (
    ("shared", "Общие"),
    (THINGS, "Дом и сеть"),
    (device_owners.NO_OWNER, "Без владельца"),
)
# Attributes travel in one MQTT message and Home Assistant keeps them with the state.
HOUSEHOLD_DEVICES = 80
# A device nobody named is known by its hardware address; the family's wall does not show those.
_ADDRESS = re.compile(r"^(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}$", re.IGNORECASE)
DEVICE = {
    "identifiers": ["homesec"],
    "name": "HomeSec",
    "manufacturer": "Luna Assistant",
    "model": "HomeSec",
}


class Publisher(Protocol):
    def publish(self, topic: str, payload: str, retain: bool) -> None: ...


def _clock(moment: datetime | None) -> str | None:
    return f"{moment:%H:%M}" if moment is not None else None


def _internet_left(rows: list[dict[str, Any]]) -> tuple[int | None, int | None, list[str]]:
    """Minutes of the whole-internet limit still left today, the limit, and the limits used up."""
    left = limit = None
    spent = []
    for row in rows:
        if row["used"] >= row["limit"]:
            spent.append(row["label"])
        if row["category"] == "internet":
            left = max(row["limit"] - row["used"], 0)
            limit = row["limit"]
    return left, limit, spent


def kid_state(db: Session, person: Person, now: datetime | None = None) -> dict[str, Any]:
    """One child's internet as a short Russian line and the facts behind it."""
    now = now or datetime.now()
    devices = list(
        db.scalars(select(Device).where(Device.person_id == person.id, Device.kind == "personal"))
    )
    if not devices:
        return {"state": "Нет устройств", "kind": "no_devices"}
    rows = quota.progress(db, devices[:1], now).get(devices[0].id, [])
    left, limit, spent = _internet_left(rows)
    found = house_rules.restriction(db, person.id, now)
    facts: dict[str, Any] = {
        "minutes_left": left,
        "minutes_limit": limit,
        "limits_used_up": spent,
        "devices": len(devices),
    }
    if found is not None and found["kind"] == "bedtime":
        return {"state": f"Отбой до {_clock(found['until'])}", "kind": "bedtime",
                "until": _clock(found["until"]), **facts}
    if found is not None:
        opened = found.get("open_until")
        if opened is not None:
            return {"state": f"Открыто до {_clock(opened)}", "kind": "opened",
                    "until": _clock(opened), **facts}
        return {"state": f"Пауза до {_clock(found['until'])}", "kind": "pause",
                "until": _clock(found["until"]), **facts}
    if left == 0:
        return {"state": "Лимит исчерпан", "kind": "limit", **facts}
    if left is not None:
        return {"state": f"Работает, осталось {left} мин", "kind": "on", **facts}
    return {"state": "Работает", "kind": "on", **facts}


def _value(value: Any, scale: float = 1, digits: int = 1) -> str:
    """A reading as a sensor state; "None" makes Home Assistant show it as unknown."""
    number = hosts._num(value)
    return "None" if number is None else str(round(number * scale, digits))


def _plain(text: str) -> str:
    """A bot message without its leading emoji: the panel draws its own icons."""
    head, _, rest = text.partition(" ")
    return rest if rest and not any(ch.isalnum() for ch in head) else text


def _reading(name: str, icon: str, state: str, unit: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "icon": icon, "state": state, "attributes": extra.pop("attributes", {}),
            "unit_of_measurement": unit, "state_class": "measurement", **extra}


def health(db: Session, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """The Luna server's and the Pi's latest readings, one sensor each."""
    now = now or datetime.now()
    sensors: dict[str, dict[str, Any]] = {}
    pc_at, pc = hosts.latest(db, hosts.PC) or (None, {})
    fresh = pc_at is not None and now - pc_at <= hosts.SILENT_AFTER
    if not fresh:
        pc = {}
    temp = {"device_class": "temperature", "suggested_display_precision": 0}
    sensors["pc_cpu_load"] = _reading(
        "Сервер: загрузка процессора", "mdi:cpu-64-bit", _value(pc.get("cpu_busy_pct"), digits=0),
        "%", attributes={"top_process": pc.get("top_process")})
    sensors["pc_cpu_temp"] = _reading(
        "Сервер: температура процессора", "mdi:thermometer", _value(pc.get("cpu_max_c")), "°C",
        **temp)
    sensors["pc_memory_free"] = _reading(
        "Сервер: свободная память", "mdi:memory", _value(pc.get("mem_avail_mb"), 1 / 1024), "GB",
        device_class="data_size")
    sensors["pc_swap_used"] = _reading(
        "Сервер: подкачка занята", "mdi:swap-horizontal", _value(pc.get("swap_used_mb"), 1 / 1024),
        "GB", device_class="data_size")
    for mount, object_id in (("/", "pc_disk_root_free"), ("/data", "pc_disk_data_free")):
        sensors[object_id] = _reading(
            f"Сервер: свободно на диске {mount}", "mdi:harddisk",
            _value((pc.get("disks") or {}).get(mount), digits=0), "%")
    ages = pc.get("backup_age_h") or {}
    known = [hosts._num(a) for a in ages.values()]
    sensors["pc_backup_age"] = _reading(
        "Сервер: возраст резервных копий", "mdi:backup-restore",
        _value(max((a for a in known if a is not None), default=None)), "h",
        attributes={hosts.BACKUP_NAMES.get(k, k): v for k, v in ages.items()})
    down = [hosts.SERVICE_NAMES.get(n, n) for n in pc.get("services_down") or []]
    sensors["pc_services_down"] = {
        "name": "Сервер: службы не работают", "icon": "mdi:alert-circle-outline",
        "state": str(len(down)) if fresh else "None", "attributes": {"services": down},
        "state_class": "measurement"}
    boot = pc.get("boot") or {}
    sensors["pc_memory_kills"] = {
        "name": "Сервер: процессы, остановленные из-за памяти", "icon": "mdi:memory",
        "state": _value(pc.get("oom_kills"), digits=0), "state_class": "measurement",
        "attributes": {"last": pc.get("oom_last"), "since": boot.get("started")}}
    sensors["pc_last_report"] = {
        "name": "Сервер: последний отчёт", "icon": "mdi:clock-check-outline",
        "state": pc_at.astimezone().isoformat() if pc_at else "None", "attributes": {},
        "device_class": "timestamp"}
    pi_at, pi = hosts.latest(db, hosts.PI) or (None, {})
    if pi_at is None or now - pi_at > hosts.SILENT_AFTER:
        pi = {}
    sensors["pi_cpu_temp"] = _reading(
        "Raspberry Pi: температура", "mdi:thermometer", _value(pi.get("cpu_c")), "°C", **temp)
    sensors["pi_memory_free"] = _reading(
        "Raspberry Pi: свободная память", "mdi:memory", _value(pi.get("mem_avail_mb"), digits=0),
        "MB", device_class="data_size")
    sensors["pi_disk_free"] = _reading(
        "Raspberry Pi: свободно на диске", "mdi:sd",
        _value((pi.get("disks") or {}).get("/"), digits=0), "%")
    return sensors


def attention(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """What HomeSec has warned the owner about and not yet seen cleared, as short lines."""
    now = now or datetime.now()
    alerted = hosts._alerted(db)
    items: list[dict[str, str]] = []
    for host in (hosts.PC, hosts.PI):
        found = hosts.latest(db, host)
        if found is None:
            continue
        at, data = found
        if host == hosts.PC and now - at > hosts.SILENT_AFTER:
            items.append({"key": "pc:silent", "text": f"Сервер Луны молчит с {at:%H:%M}."})
            continue
        current = hosts.problems(host, data)
        for key in sorted(k for k in alerted if k in current):
            items.append({"key": key, "text": _plain(current[key])})
    return {
        "name": "Требует внимания", "icon": "mdi:alert-outline", "state": str(len(items)),
        "attributes": {"items": items}, "state_class": "measurement"}


def network(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """Devices on the network now, by kind, out of all HomeSec knows."""
    now = now or datetime.now()
    devices = list(db.scalars(select(Device)))
    online = [d for d in devices if device_owners.is_online(d, now)]
    kinds: dict[str, int] = {}
    for device in devices:
        kinds[device.kind or "personal"] = kinds.get(device.kind or "personal", 0) + 1
    return {
        "name": "Устройства в сети", "icon": "mdi:lan-connect", "state": str(len(online)),
        "attributes": {"known": len(devices), "by_kind": kinds}, "state_class": "measurement"}


def _listed(device: Device, now: datetime) -> dict[str, Any]:
    """One device as the wall panel lists it: its name and when it was last on the network.

    The time is left out while the device is online, so the list changes only when a device
    comes or goes, not every few minutes."""
    online = device_owners.is_online(device, now)
    seen = None if online or device.last_seen is None else device.last_seen
    names = (n.strip() for n in (device.name, device.hostname))
    return {
        "name": next((n for n in names if n and not _ADDRESS.match(n)), "Без имени"),
        "online": online,
        "seen": seen.isoformat(timespec="minutes") if seen else None,
    }


def household(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """Who is on the home network by their own devices, and every device under whose it is.

    A person counts as online with any personal device of theirs online: this says the device
    is at home on the home network, not that the person is."""
    now = now or datetime.now()
    people = sorted(db.scalars(select(Person)),
                    key=lambda p: (HOUSEHOLD_ROLES.index(p.role) if p.role in HOUSEHOLD_ROLES
                                   else len(HOUSEHOLD_ROLES), p.name))
    devices = sorted(db.scalars(select(Device)),
                     key=lambda d: (not device_owners.is_online(d, now),
                                    -(d.last_seen.timestamp() if d.last_seen else 0), d.name))
    by_section: dict[str, list[Device]] = {}
    for device in devices[:HOUSEHOLD_DEVICES]:
        section = device_owners.section_of(device)
        by_section.setdefault(THINGS if section in ("iot", "infra") else section, []).append(device)
    groups: list[dict[str, Any]] = []
    at_home = 0
    for person in people:
        own = by_section.get(f"p{person.id}", [])
        if not own and person.role not in HOUSEHOLD_ROLES:
            continue
        listed = [_listed(d, now) for d in own]
        online = sum(d["online"] for d in listed)
        at_home += bool(online) and person.role in HOUSEHOLD_ROLES
        groups.append({"key": f"p{person.id}", "title": person.name, "role": person.role,
                       "online": online, "devices": listed})
    for key, title in HOUSEHOLD_SECTIONS:
        listed = [_listed(d, now) for d in by_section.get(key, [])]
        if listed:
            groups.append({"key": key, "title": title, "role": None,
                           "online": sum(d["online"] for d in listed), "devices": listed})
    return {
        "name": "Кто в сети дома", "icon": "mdi:home-account", "state": str(at_home),
        "attributes": {"groups": groups, "not_listed": max(len(devices) - HOUSEHOLD_DEVICES, 0)},
        "state_class": "measurement"}


def router(stats: dict[str, Any] | None, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """The router's load and the internet port's speed and traffic; unknown when unreachable."""
    now = now or datetime.now()
    s = stats or {}
    rate = {"device_class": "data_rate", "suggested_display_precision": 1}
    total = {"device_class": "data_size", "state_class": "total_increasing",
             "suggested_display_precision": 2}
    port = {"interface": s.get("wan"), "link": s.get("wan_up")}
    sensors: dict[str, dict[str, Any]] = {}
    sensors["router_download"] = _reading(
        "Интернет: приём сейчас", "mdi:download", _value(s.get("rx_bps"), 1e-6), "Mbit/s", **rate)
    sensors["router_upload"] = _reading(
        "Интернет: отдача сейчас", "mdi:upload", _value(s.get("tx_bps"), 1e-6), "Mbit/s", **rate)
    # Bytes since the router started; Home Assistant's statistics treat a drop as a restart, so
    # traffic per day or month comes from them without counting here.
    sensors["router_received"] = _reading(
        "Интернет: принято", "mdi:download-network", _value(s.get("rx_bytes"), 1e-9, 3), "GB",
        attributes=port, **total)
    sensors["router_sent"] = _reading(
        "Интернет: отправлено", "mdi:upload-network", _value(s.get("tx_bytes"), 1e-9, 3), "GB",
        attributes=port, **total)
    sensors["router_connections"] = _reading(
        "Роутер: соединений", "mdi:connection", _value(s.get("connections"), digits=0), "")
    sensors["router_connections"].pop("unit_of_measurement")
    mb = 1 / 2**20
    sensors["router_cpu_load"] = _reading(
        "Роутер: загрузка процессора", "mdi:router-network",
        _value(s.get("cpu_load"), digits=0), "%")
    sensors["router_memory_free"] = _reading(
        "Роутер: свободная память", "mdi:memory", _value(s.get("memory_free"), mb, 0), "MB",
        device_class="data_size", attributes={"total_mb": _value(s.get("memory_total"), mb, 0)})
    sensors["router_flash_free"] = _reading(
        "Роутер: свободно во флеш-памяти", "mdi:chip", _value(s.get("flash_free"), mb, 2),
        "MB", device_class="data_size",
        attributes={"total_mb": _value(s.get("flash_total"), mb, 0)})
    uptime = hosts._num(s.get("uptime_s"))
    started = (now - timedelta(seconds=uptime)).replace(second=0, microsecond=0) if uptime else None
    sensors["router_started"] = {
        "name": "Роутер: включён с", "icon": "mdi:restart", "device_class": "timestamp",
        "state": started.astimezone().isoformat() if started else "None",
        "attributes": {"version": s.get("version"), "board": s.get("board")}}
    return sensors


def read_router() -> dict[str, Any] | None:
    """One read-only API session for the figures above; None when the router does not answer."""
    try:
        with mikrotik.api_session() as api:
            return mikrotik.router_stats(api)
    except mikrotik.MikrotikError as exc:
        log.warning("router figures unavailable: %s", exc)
        return None


def panel_sensors(db: Session, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """Whether the wall panel may ask for the parents' code now, and the Pi's last answer to it."""
    control = panel.status(db, now)
    reply = panel.last_reply(db)
    return {
        "panel_control": {
            "name": "Пульт: действия родителей", "icon": "mdi:shield-key-outline",
            "state": control.pop("state"),
            "attributes": {**control, "digits": panel.KEYPAD_DIGITS,
                           "pause_minutes": list(panel.PAUSE_MINUTES),
                           "give_minutes": list(panel.GIVE_MINUTES)}},
        "panel_reply": {
            "name": "Пульт: ответ HomeSec", "icon": "mdi:message-reply-text-outline",
            "state": reply["id"] or "none", "attributes": reply},
    }


def snapshot(
    db: Session, now: datetime | None = None, router_stats: dict[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    """Every sensor this module publishes: object id -> discovery config and state."""
    sensors: dict[str, dict[str, Any]] = {}
    for person in db.scalars(select(Person).where(Person.role == "kid").order_by(Person.name)):
        state = kid_state(db, person, now)
        sensors[f"person_{person.id}_internet"] = {
            "name": f"Интернет: {person.name}",
            "icon": "mdi:web-clock",
            "state": state.pop("state"),
            "attributes": state,
        }
    unowned = next(
        (s["count"] for s in device_owners.overview(db) if s["key"] == device_owners.NO_OWNER), 0
    )
    sensors["unowned_devices"] = {
        "name": "Устройства без владельца",
        "icon": "mdi:devices",
        "state": str(unowned),
        "attributes": {},
        "state_class": "measurement",
    }
    sensors["devices_online"] = network(db, now)
    sensors["household"] = household(db, now)
    sensors["attention"] = attention(db, now)
    sensors.update(health(db, now))
    sensors.update(router(router_stats, now))
    sensors.update(panel_sensors(db, now))
    return sensors


def _config(object_id: str, sensor: dict[str, Any]) -> dict[str, Any]:
    config = {
        "name": sensor["name"],
        "unique_id": f"homesec_{object_id}",
        "default_entity_id": f"sensor.homesec_{object_id}",
        "icon": sensor["icon"],
        "state_topic": f"{BASE}/{object_id}/state",
        "json_attributes_topic": f"{BASE}/{object_id}/attributes",
        "availability_topic": AVAILABILITY,
        "device": DEVICE,
    }
    shown = ("state_class", "unit_of_measurement", "device_class", "suggested_display_precision")
    for key in shown:
        if key in sensor:
            config[key] = sensor[key]
    return config


def _send(client: Publisher, object_id: str, sensor: dict[str, Any]) -> None:
    # Attributes first: whoever waits for the state to change then reads the facts that go with it.
    attributes = json.dumps(sensor["attributes"], ensure_ascii=False)
    client.publish(f"{BASE}/{object_id}/attributes", attributes, True)
    client.publish(f"{BASE}/{object_id}/state", sensor["state"], True)


def publish(
    db: Session, client: Publisher, now: datetime | None = None,
    router_stats: dict[str, Any] | None = None,
) -> int:
    """Send discovery, states and attributes; take back sensors of people who are gone."""
    sensors = snapshot(db, now, router_stats)
    for object_id, sensor in sensors.items():
        topic = f"{DISCOVERY_PREFIX}/sensor/{BASE}/{object_id}/config"
        client.publish(topic, json.dumps(_config(object_id, sensor), ensure_ascii=False), True)
        _send(client, object_id, sensor)
    before = set(filter(None, kv_get(db, PUBLISHED_KEY).split(",")))
    for gone in sorted(before - set(sensors)):
        client.publish(f"{DISCOVERY_PREFIX}/sensor/{BASE}/{gone}/config", "", True)
    if before != set(sensors):
        kv_set(db, PUBLISHED_KEY, ",".join(sorted(sensors)))
    return len(sensors)


def answer_panel(
    db: Session, client: Publisher, payload: bytes, now: datetime | None = None
) -> bool:
    """Act on one message from the wall panel and publish the answer at once, with the next
    one-time value. False when the message was not a command."""
    if len(payload) > MAX_COMMAND_BYTES:
        log.warning("panel command too long, ignored")
        return False
    if panel.handle(db, payload.decode("utf-8", "replace"), now) is None:
        return False
    for object_id, sensor in panel_sensors(db, now).items():
        _send(client, object_id, sensor)
    return True


class Bridge:
    """One MQTT connection for the life of the process; paho reconnects on its own."""

    def __init__(self) -> None:
        self._client: Any = None
        self._lock = threading.Lock()

    def _connect(self) -> Any:
        import paho.mqtt.client as mqtt

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="homesec")
        client.username_pw_set(settings.mqtt_user, settings.mqtt_password)
        client.will_set(AVAILABILITY, "offline", qos=1, retain=True)
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=5, max_delay=120)
        client.connect_async(settings.mqtt_host, settings.mqtt_port, keepalive=60)
        client.loop_start()
        return client

    @staticmethod
    def _on_connect(client: Any, *_: Any) -> None:
        client.publish(AVAILABILITY, "online", qos=1, retain=True)
        client.subscribe(PANEL_COMMANDS, qos=1)  # again after every reconnect

    def _on_message(self, _client: Any, _userdata: Any, message: Any) -> None:
        if message.topic != PANEL_COMMANDS or message.retain:
            return  # a command is an act of now, never something the broker kept
        session = dbmod.session()
        try:
            answer_panel(session, self, message.payload)
        except Exception:
            log.exception("panel command failed")
        finally:
            session.close()

    def publish(self, topic: str, payload: str, retain: bool) -> None:
        self._client.publish(topic, payload, qos=1, retain=retain)

    def tick(self, db: Session) -> None:
        with self._lock:
            if self._client is None:
                self._client = self._connect()
            if not self._client.is_connected():
                log.warning("mqtt broker not connected yet, skipping this minute")
                return
            publish(db, self, router_stats=read_router())

    def stop(self) -> None:
        with self._lock:
            if self._client is not None:
                if self._client.is_connected():
                    sent = self._client.publish(AVAILABILITY, "offline", qos=1, retain=True)
                    sent.wait_for_publish(timeout=2)
                self._client.loop_stop()
                self._client.disconnect()
                self._client = None


bridge = Bridge()

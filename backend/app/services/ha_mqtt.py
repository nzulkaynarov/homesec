"""A read-only picture of the family's internet for Home Assistant, published over MQTT.

The Pi stays the only one that decides; Home Assistant only shows. Each child gets a sensor
«Интернет: <имя>» (on, bedtime, pause, limit used up), and one more counts the devices
nobody has claimed yet. Entities appear in Home Assistant by MQTT discovery and turn
unavailable when this process stops (the broker publishes the last will).
Off unless HS_MQTT_HOST is set."""

import json
import logging
import threading
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Device, Person, kv_get, kv_set
from . import device_owners, house_rules, quota

log = logging.getLogger("homesec.ha_mqtt")

DISCOVERY_PREFIX = "homeassistant"
BASE = "homesec"
AVAILABILITY = f"{BASE}/status"
PUBLISHED_KEY = "ha_mqtt_published"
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


def _internet_left(rows: list[dict[str, Any]]) -> tuple[int | None, list[str]]:
    """Minutes of the whole-internet limit still left today, and the limits used up."""
    left = None
    spent = []
    for row in rows:
        if row["used"] >= row["limit"]:
            spent.append(row["label"])
        if row["category"] == "internet":
            left = max(row["limit"] - row["used"], 0)
    return left, spent


def kid_state(db: Session, person: Person, now: datetime | None = None) -> dict[str, Any]:
    """One child's internet as a short Russian line and the facts behind it."""
    now = now or datetime.now()
    devices = list(
        db.scalars(select(Device).where(Device.person_id == person.id, Device.kind == "personal"))
    )
    if not devices:
        return {"state": "Нет устройств", "kind": "no_devices"}
    rows = quota.progress(db, devices[:1], now).get(devices[0].id, [])
    left, spent = _internet_left(rows)
    found = house_rules.restriction(db, person.id, now)
    facts: dict[str, Any] = {"minutes_left": left, "limits_used_up": spent, "devices": len(devices)}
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


def snapshot(db: Session, now: datetime | None = None) -> dict[str, dict[str, Any]]:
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
    if "state_class" in sensor:
        config["state_class"] = sensor["state_class"]
    return config


def publish(db: Session, client: Publisher, now: datetime | None = None) -> int:
    """Send discovery, states and attributes; take back sensors of people who are gone."""
    sensors = snapshot(db, now)
    for object_id, sensor in sensors.items():
        topic = f"{DISCOVERY_PREFIX}/sensor/{BASE}/{object_id}/config"
        client.publish(topic, json.dumps(_config(object_id, sensor), ensure_ascii=False), True)
        client.publish(f"{BASE}/{object_id}/state", sensor["state"], True)
        attributes = json.dumps(sensor["attributes"], ensure_ascii=False)
        client.publish(f"{BASE}/{object_id}/attributes", attributes, True)
    before = set(filter(None, kv_get(db, PUBLISHED_KEY).split(",")))
    for gone in sorted(before - set(sensors)):
        client.publish(f"{DISCOVERY_PREFIX}/sensor/{BASE}/{gone}/config", "", True)
    if before != set(sensors):
        kv_set(db, PUBLISHED_KEY, ",".join(sorted(sensors)))
    return len(sensors)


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
        client.on_connect = lambda c, *_: c.publish(AVAILABILITY, "online", qos=1, retain=True)
        client.reconnect_delay_set(min_delay=5, max_delay=120)
        client.connect_async(settings.mqtt_host, settings.mqtt_port, keepalive=60)
        client.loop_start()
        return client

    def publish(self, topic: str, payload: str, retain: bool) -> None:
        self._client.publish(topic, payload, qos=1, retain=retain)

    def tick(self, db: Session) -> None:
        with self._lock:
            if self._client is None:
                self._client = self._connect()
            if not self._client.is_connected():
                log.warning("mqtt broker not connected yet, skipping this minute")
                return
            publish(db, self)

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

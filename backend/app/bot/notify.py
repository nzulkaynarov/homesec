"""Наблюдатель журнала событий: вычитывает новые записи, требующие
уведомления (новые устройства, заявки с портала, блокировки по квоте),
и отдаёт их боту. Курсор
(id последнего обработанного события) хранится в kv_state, поэтому переживает
рестарты; при самом первом запуске история пропускается, чтобы не заспамить
чат старыми событиями."""

import re
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import BonusRequest, Device, EventLog, kv_get, kv_set
from ..services.quota import QUOTA_CATEGORY_LABELS

CURSOR_KEY = "bot_last_event_id"
NOTIFY_KINDS = ("device_new", "register_request", "device_maybe_same",
                "quota_block", "quota_warn", "bonus_request", "stray_address")

_MAC_RE = re.compile(r"([0-9A-F]{2}(?::[0-9A-F]{2}){5})", re.IGNORECASE)
_REQ_RE = re.compile(r"req#(\d+)")
_IP_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
# A quota warning starts with our own words and the limit's label; the device name comes later.
_WARN_RE = re.compile(r"^Квота «([^»]+)»")
_CATEGORY_BY_LABEL = {label: category for category, label in QUOTA_CATEGORY_LABELS.items()}


@dataclass
class Notification:
    kind: str  # тип события из NOTIFY_KINDS
    device: Device
    message: str  # исходный текст события
    extra_device: Device | None = None  # для maybe_same: устройство-оригинал
    request_id: int | None = None  # для bonus_request: id заявки на бонус
    event_id: int = 0  # the journal row, so the cursor moves only past what was delivered
    category: str | None = None  # for quota_warn and quota_block: which limit it is about
    address: str | None = None  # for stray_address: the hand-set address that was blocked


def _category(event: EventLog) -> str | None:
    if event.kind == "quota_block":
        return "internet"  # only the internet limit switches a device off
    found = _WARN_RE.match(event.message) if event.kind == "quota_warn" else None
    return _CATEGORY_BY_LABEL.get(found.group(1)) if found else None


def latest_event_id(db: Session) -> int:
    return db.scalar(select(func.max(EventLog.id))) or 0


def mark_sent(db: Session, event_id: int) -> None:
    """Move the cursor past events whose notifications reached the parents."""
    if event_id > int(kv_get(db, CURSOR_KEY, "0") or 0):
        kv_set(db, CURSOR_KEY, str(event_id))


def collect_notifications(
    db: Session, advance: bool = True, until: int | None = None
) -> list[Notification]:
    """Уведомления из ещё не обработанных событий. With advance the cursor moves at once;
    the bot passes advance=False and calls mark_sent after delivery, so nothing is lost."""
    max_id = until if until is not None else latest_event_id(db)
    raw = kv_get(db, CURSOR_KEY, "")
    if raw == "":
        # первый запуск: историю не рассылаем
        kv_set(db, CURSOR_KEY, str(max_id))
        return []
    last = int(raw)
    events = db.scalars(
        select(EventLog)
        .where(EventLog.id > last, EventLog.id <= max_id, EventLog.kind.in_(NOTIFY_KINDS))
        .order_by(EventLog.id)
    )
    out = []
    for e in events:
        req_id = None
        dev = None
        if e.kind == "bonus_request":
            # Номер заявки — машинная метка «[req#N]» в КОНЦЕ сообщения, а до
            # неё идёт текст ребёнка. Берём последнее вхождение и, главное,
            # устройство определяем по самой заявке в БД, а не по MAC из
            # текста: и то и другое ребёнок мог бы подделать через имя
            # устройства или поле «почему» (см. services/safetext.py).
            found = _REQ_RE.findall(e.message)
            if not found:
                continue  # без id заявки одобрять нечего
            req_id = int(found[-1])
            req = db.get(BonusRequest, req_id)
            if req is None:
                continue
            dev = db.get(Device, req.device_id)
            if dev is None:
                continue  # устройство удалили, пока заявка ждала
        macs = [m.upper() for m in _MAC_RE.findall(e.message)]
        if dev is None:
            if not macs:
                continue
            dev = db.scalar(select(Device).where(Device.mac == macs[0]))
            if dev is None:
                continue
        extra = None
        if e.kind == "device_maybe_same" and len(macs) > 1:
            extra = db.scalar(select(Device).where(Device.mac == macs[1]))
            if extra is None:
                continue  # оригинал уже объединили/удалили
        address = None
        if e.kind == "stray_address":
            # Our own text ends with the address; the repeater's name comes before it.
            found_ips = _IP_RE.findall(e.message)
            if not found_ips:
                continue
            address = found_ips[-1]
        out.append(Notification(kind=e.kind, device=dev, message=e.message,
                                extra_device=extra, request_id=req_id, event_id=e.id,
                                category=_category(e), address=address))
    if advance and max_id > last:
        kv_set(db, CURSOR_KEY, str(max_id))
    return out

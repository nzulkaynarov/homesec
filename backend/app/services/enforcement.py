"""Ядро HomeSec: считает желаемое состояние сети из базы (устройства, группы,
правила-расписания, политики) и приводит к нему MikroTik и AdGuard Home.

Вызывается планировщиком раз в минуту и сразу после любого изменения в панели.
Идемпотентно: применяются только отличия."""

import fcntl
import json
import logging
import os
import socket
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    GROUP_ADDRESS_LISTS,
    Device,
    DeviceMac,
    GroupPolicy,
    Rule,
    is_random_mac,
    kv_get,
    kv_set,
    log_event,
)
from . import adguard, mikrotik, pause_state, quota, unlock
from .adguard import SERVICE_CATEGORIES
from .safetext import clean_label

log = logging.getLogger("homesec.enforce")

# Известные публичные DoH-серверы: HTTPS к ним дропается для управляемых
# устройств (обычный DNS на порт 53 к этим же адресам перехватывает NAT).
DOH_SERVER_IPS = {
    "8.8.8.8", "8.8.4.4",                    # dns.google
    "1.1.1.1", "1.0.0.1",                    # cloudflare-dns.com
    "104.16.248.249", "104.16.249.249",      # cloudflare-dns.com (CDN)
    "9.9.9.9", "149.112.112.112",            # dns.quad9.net
    "208.67.222.222", "208.67.220.220",      # doh.opendns.com
    "94.140.14.14", "94.140.15.15",          # dns.adguard-dns.com
    "76.76.2.0", "76.76.10.0",               # freedns.controld.com
    "185.222.222.222", "45.11.45.11",        # dns.sb
}


def get_self_ips() -> set[str]:
    """IP самой малинки — их НЕЛЬЗЯ добавлять в списки контроля, иначе AdGuard
    (на этом же хосте) окажется «управляемым» и его upstream-трафик срежется
    правилами блокировки, и весь дом останется без DNS.

    Автоопределение (маршрут + hostname) — основной путь, но оно может отдать
    пустой набор (нет маршрута по умолчанию в момент старта, hostname без A-записи).
    Пустой набор — авария: тогда снимается ЕДИНСТВЕННАЯ защита малинки. Поэтому
    к автоопределению всегда добавляется статический якорь HS_SELF_IPS (по
    умолчанию LAN-адрес Pi) — он работает, даже если автоопределение отвалилось.
    Реальная защита от пустого набора — fail-closed в reconcile()."""
    ips: set[str] = set()
    for part in settings.self_ips.split(","):  # статический якорь из конфига
        part = part.strip()
        if part:
            ips.add(part)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))  # пакет не шлётся, только выбирается маршрут
        ips.add(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(str(info[4][0]))
    except OSError:
        pass
    ips.discard("127.0.0.1")
    return ips


# Один писатель на роутере за раз: reconcile зовут планировщик и веб-хендлеры
# панели (один процесс) И бот (отдельный процесс homesec-bot). Без межпроцессной
# блокировки два address_list_sync (read-modify-write) наложились бы и дали дубли
# в hs-списках. Файловый flock снимается ядром автоматически при смерти процесса.
_RECONCILE_LOCK_PATH = os.path.join(
    os.path.dirname(os.path.abspath(settings.database_path)) or ".",
    ".homesec-reconcile.lock",
)


@contextmanager
def _reconcile_lock():
    f = open(_RECONCILE_LOCK_PATH, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX)  # ждёт, пока освободит другой процесс
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()


# Троттлинг журнала ошибок: когда роутер/AdGuard недоступны, reconcile-тик раз в
# минуту иначе спамил бы событие error (→ пуш в бот) каждые 60 секунд. В journald
# (log.warning) пишем всегда, в БД/бот — не чаще, чем раз в _ERROR_LOG_COOLDOWN.
_last_error_log: dict[str, datetime] = {}
_ERROR_LOG_COOLDOWN = timedelta(minutes=30)


def _log_error_throttled(db: Session, key: str, msg: str) -> None:
    now = datetime.now()
    last = _last_error_log.get(key)
    if last is None or now - last >= _ERROR_LOG_COOLDOWN:
        _last_error_log[key] = now
        log_event(db, "error", msg)


LAST_OK_KEY = "reconcile_last_ok"
LAST_ERROR_KEY = "reconcile_last_error"
# Which part failed last (mikrotik, adguard, queues, self_ip, unexpected), comma-separated:
# parents are told the reason in plain words, the error text above is for the log.
LAST_CAUSES_KEY = "reconcile_last_causes"
STALE_AFTER = timedelta(minutes=5)


def _fail(db: Session, summary: dict, key: str, msg: str) -> None:
    summary["ok"] = False
    summary["errors"].append(msg)
    summary.setdefault("causes", []).append(key)
    log.warning("%s", msg)
    _log_error_throttled(db, key, msg)


def _record_outcome(db: Session, summary: dict) -> None:
    """Remember the last full success, so a silent stop of enforcement can be noticed."""
    try:
        if summary["ok"]:
            kv_set(db, LAST_OK_KEY, datetime.now().isoformat(timespec="seconds"))
            kv_set(db, LAST_CAUSES_KEY, "")
        else:
            kv_set(db, LAST_ERROR_KEY, "; ".join(summary["errors"])[:300])
            causes = dict.fromkeys(summary.get("causes", []))
            kv_set(db, LAST_CAUSES_KEY, ",".join(causes))
    except Exception:  # noqa: BLE001 — the marker must never break enforcement itself
        log.exception("could not record the reconcile outcome")
        db.rollback()


def enforcement_status(db: Session, now: datetime | None = None) -> tuple[bool, str]:
    """(fresh, last error): fresh while the last full success is younger than STALE_AFTER."""
    now = now or datetime.now()
    last_ok = kv_get(db, LAST_OK_KEY)
    try:
        fresh = bool(last_ok) and now - datetime.fromisoformat(last_ok) < STALE_AFTER
    except ValueError:
        fresh = False
    return fresh, kv_get(db, LAST_ERROR_KEY)


def last_causes(db: Session) -> list[str]:
    """Which parts failed in the last unsuccessful pass; empty after a success."""
    return [cause for cause in kv_get(db, LAST_CAUSES_KEY, "").split(",") if cause]


def rule_is_active(rule: Rule, now: datetime | None = None) -> bool:
    if not rule.enabled:
        return False
    now = now or datetime.now()
    try:
        days = {int(d) for d in rule.days.split(",") if d.strip() != ""}
        start = datetime.strptime(rule.start_time, "%H:%M").time()
        end = datetime.strptime(rule.end_time, "%H:%M").time()
    except ValueError:
        return False
    t = now.time()
    if start <= end:
        return now.weekday() in days and start <= t < end
    # Окно через полночь: до полуночи — день начала, после — предыдущий день
    if t >= start:
        return now.weekday() in days
    if t < end:
        return (now - timedelta(days=1)).weekday() in days
    return False


def _release_stale_ip(db: Session, devices: list[Device], owner: Device, ip: str) -> None:
    """DHCP выдал ip устройству owner — забираем его у всех остальных.
    Протухший адрес (обычно после ротации «приватного» MAC: старая запись
    держит IP, который DHCP уже выдал новому MAC) иначе дублируется в базе,
    а AdGuard отвергает клиентов с одинаковым ids → 400 на clients/update
    каждый reconcile-тик. Ловили вживую (16:33–17:22, 2026-07-15)."""
    if not ip:
        return
    for other in devices:
        if other.id != owner.id and other.ip == ip:
            other.ip = ""
            db.commit()
            log_event(db, "ip_conflict",
                      f"IP {ip} переехал к «{owner.name}» ({owner.mac}); "
                      f"у «{other.name}» ({other.mac}) адрес сброшен.")


SEEN_STEP = timedelta(minutes=5)  # coarse enough to spare the SD card a write every minute


def mark_seen(
    db: Session, devices: list[Device], online: set[str], now: datetime | None = None
) -> None:
    """Remember when each device was last online, for the bot's 'seen N days ago'."""
    now = now or datetime.now()
    changed = False
    for dev in devices:
        if (
            dev.ip
            and dev.ip in online
            and (dev.last_seen is None or now - dev.last_seen >= SEEN_STEP)
        ):
            dev.last_seen = now
            changed = True
    if changed:
        db.commit()


def _same_hostname(devices: list[Device], hostname: str) -> list[Device]:
    key = hostname.casefold()
    return [d for d in devices if d.hostname and d.hostname.casefold() == key]


def _rotation_target(db: Session, twins: list[Device], answering: set[str] | None) -> Device | None:
    """The device a new private address belongs to, when nothing else can claim it.

    Phones, watches and laptops change their private address, and the family has
    several devices called "iPhone". So it folds only when every record with this
    name is one person's private-address device and none of them is answering on
    its own address right now: two devices cannot be one."""
    if answering is None or not twins:
        return None
    if len({d.person_id for d in twins}) != 1 or twins[0].person_id is None:
        return None
    if any(d.kind != "personal" or not d.mac_is_random for d in twins):
        return None
    ids = [d.id for d in twins]
    macs = {
        m.upper() for m in db.scalars(select(DeviceMac.mac).where(DeviceMac.device_id.in_(ids)))
    }
    if (macs | {d.mac.upper() for d in twins}) & answering:
        return None
    return min(twins, key=lambda d: d.id)


def _fold_into(db: Session, target: Device, mac: str, ip: str) -> None:
    row = db.scalar(select(DeviceMac).where(DeviceMac.mac == mac))
    if row is None:
        db.add(DeviceMac(device_id=target.id, mac=mac))
    else:  # left behind by a deleted device
        row.device_id = target.id
    if ip:
        target.ip = ip
    db.commit()
    log_event(
        db, "device_merged", f"«{target.name}» сменил приватный адрес, новый {mac} записан к нему."
    )


def known_macs(db: Session) -> dict[str, Device]:
    """Every address of every device, primary and folded ones, upper case."""
    devices = {d.id: d for d in db.scalars(select(Device))}
    known = {d.mac.upper(): d for d in devices.values()}
    for row in db.scalars(select(DeviceMac)):
        device = devices.get(row.device_id)
        if device is not None:
            known.setdefault(row.mac.upper(), device)
    return known


def follow_arp(
    db: Session,
    devices: list[Device],
    live: list[tuple[str, str]],
    leased: dict[str, str] | None = None,
) -> list[Device]:
    """Catch devices with a hand-set address, which DHCP never reports.

    A known device that answers on another address gets that address, so its
    rules follow it; an unknown one becomes a new device like any other.

    A Wi-Fi repeater answers the router in its own name for every device behind
    it. `leased` ({ip: MAC} of held DHCP leases) tells those apart: an address
    DHCP gave to someone else stays theirs, and a repeater that holds a lease
    of its own stays on it. Only infrastructure is trusted this way, so a phone
    that takes another device's address by hand is still followed."""
    known = known_macs(db)
    leased = leased or {}
    holders = set(leased.values())
    by_mac: dict[str, set[str]] = {}
    for ip, mac in live:
        by_mac.setdefault(mac, set()).add(ip)
    for mac, ips in sorted(by_mac.items()):
        dev = known.get(mac)
        if dev is not None and dev.kind == "infra":
            ips = {ip for ip in ips if leased.get(ip, mac) == mac}
            if not ips or mac in holders:
                continue
        if dev is not None:
            if dev.ip in ips:
                continue
            ip = sorted(ips)[0]
            dev.ip = ip
            db.commit()
            log_event(
                db, "ip_manual", f"«{dev.name}» ({mac}) отвечает на адресе {ip}, адрес обновлён."
            )
            _release_stale_ip(db, devices, dev, ip)
            continue
        ip = sorted(ips)[0]
        dev = Device(mac=mac, ip=ip, name=mac, hostname="")
        db.add(dev)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            continue
        row = db.scalar(select(DeviceMac).where(DeviceMac.mac == mac))
        if row is None:
            db.add(DeviceMac(device_id=dev.id, mac=mac))
        else:
            row.device_id = dev.id
        db.commit()
        note = " ⚠️ случайный MAC" if is_random_mac(mac) else ""
        message = f"Новое устройство: {mac} ({mac}, {ip}), адрес задан вручную{note}"
        log_event(db, "device_new", message)
        _release_stale_ip(db, devices, dev, ip)
        devices.append(dev)
    return devices


STRAY_KEY = "stray_addresses"
STRAY_HOLD = timedelta(hours=24)


def stray_addresses(
    db: Session,
    live: list[tuple[str, str]],
    leased: dict[str, str],
    now: datetime | None = None,
) -> tuple[set[str], dict[str, Device]]:
    """Hand-set addresses behind a Wi-Fi repeater: (all of them held, {new one: its repeater}).

    The repeater answers the router for every device behind it, so a device that
    sets its address by hand there shows no hardware address of its own and
    follow_arp cannot tell whose it is. Such an address has no DHCP lease and is
    no known device's address; it is held blocked until DHCP hands it out, a
    device is recorded on it, or nothing has answered on it for a day. The hold
    outlives the router's short memory of the address, or a sleeping device
    would get a free minute at every wake-up."""
    now = now or datetime.now()
    known = known_macs(db)
    holders = set(leased.values())
    taken = {dev.ip for dev in known.values() if dev.ip}
    raw = kv_get(db, STRAY_KEY, "")
    held: dict[str, datetime] = {}
    try:
        for ip, seen in json.loads(raw or "{}").items():
            held[ip] = datetime.fromisoformat(seen)
    except (ValueError, TypeError, AttributeError):
        held = {}  # an unreadable note must not stop the whole reconcile
    fresh: dict[str, Device] = {}
    for ip, mac in live:
        dev = known.get(mac)
        if dev is None or dev.kind != "infra" or mac not in holders:
            continue
        if ip in leased or ip in taken:
            continue
        if ip not in held:
            fresh[ip] = dev
            held[ip] = now
        elif now - held[ip] >= SEEN_STEP:  # coarse, to spare the SD card
            held[ip] = now
    held = {
        ip: seen
        for ip, seen in held.items()
        if ip not in leased and ip not in taken and now - seen < STRAY_HOLD
    }
    note = json.dumps(
        {ip: seen.isoformat(timespec="seconds") for ip, seen in held.items()}, sort_keys=True
    )
    if note != (raw or "{}"):
        kv_set(db, STRAY_KEY, note)
    return set(held), fresh


def discover_devices(db: Session, api, answering: set[str] | None = None) -> list[Device]:
    """Синхронизирует DHCP-lease'ы с базой: новые MAC → новые устройства.
    Матчит по ВСЕМ MAC устройства (device_macs) — телефон с рандомизацией,
    объединённый с исходным устройством, не плодит дублей. Новое устройство
    с hostname существующего — кандидат на объединение (device_maybe_same)."""
    devices = list(db.scalars(select(Device)))
    known: dict[str, Device] = {d.mac.upper(): d for d in devices}
    by_id = {d.id: d for d in devices}
    for dm in db.scalars(select(DeviceMac)):
        dev = by_id.get(dm.device_id)
        if dev is not None:
            known.setdefault(dm.mac.upper(), dev)

    for lease in mikrotik.get_leases(api):
        mac = lease["mac"].upper()
        if not mac:
            continue
        # A pinned lease stays on the router after its device is gone; only an
        # address the router actually handed out proves a device is here.
        if mac not in known and lease.get("status", "bound") != "bound":
            continue
        # hostname задаёт само устройство — чистим, иначе он попадёт в текст
        # события, из которого бот достаёт MAC и номер заявки (см. safetext).
        hostname = clean_label(lease["hostname"])
        dev = known.get(mac)
        if dev is None and hostname and is_random_mac(mac):
            target = _rotation_target(db, _same_hostname(devices, hostname), answering)
            if target is not None:
                _fold_into(db, target, mac, lease["ip"])
                known[mac] = target
                _release_stale_ip(db, devices, target, lease["ip"])
                continue
        if dev is None:
            dev = Device(mac=mac, ip=lease["ip"], name=hostname or mac, hostname=hostname)
            db.add(dev)
            try:
                db.commit()
            except IntegrityError:
                # Другой процесс (бот или планировщик) успел создать это же
                # устройство между нашим select и commit — UNIQUE по mac упал.
                # Берём существующее, дублей не плодим; ip/hostname подтянет
                # следующий тик через ветку обновления ниже.
                db.rollback()
                dev = db.scalar(select(Device).where(Device.mac == mac))
                if dev is not None:
                    known[mac] = dev
                    by_id[dev.id] = dev
                continue
            try:
                db.add(DeviceMac(device_id=dev.id, mac=mac))
                db.commit()
            except IntegrityError:
                # Строка device_macs с этим MAC осталась от удалённого раньше
                # устройства (FK в SQLite выключены, каскада нет). Раньше этот
                # commit не был защищён, IntegrityError улетал наружу и ронял
                # ВЕСЬ reconcile-тик: в эту минуту не применялись ни блокировки,
                # ни квоты. Перевешиваем осиротевшую строку на новое устройство.
                db.rollback()
                orphan = db.scalar(select(DeviceMac).where(DeviceMac.mac == mac))
                if orphan is not None:
                    orphan.device_id = dev.id
                    db.commit()
                    log.info("device_macs: осиротевшая строка %s перевешена на #%s",
                             mac, dev.id)
            known[mac] = dev
            by_id[dev.id] = dev
            note = " ⚠️ случайный MAC" if is_random_mac(mac) else ""
            log_event(db, "device_new",
                      f"Новое устройство: {dev.name} ({mac}, {lease['ip']}){note}")
            if hostname:
                twins = [d for d in devices if d.hostname == hostname and d.id != dev.id]
                twin = twins[0] if twins else None
                if twin is not None:
                    # Наследуем владельца, блокировку и ограничение скорости близнеца,
                    # чтобы ротация приватного MAC не снимала родительский контроль мгновенно.
                    # When several people own devices with this name, any choice could
                    # hand a stranger's phone an adult's rights, so the owner stays empty.
                    if twin.person_id is not None and len({d.person_id for d in twins}) == 1:
                        dev.person_id = twin.person_id
                    if twin.blocked_manual:
                        dev.blocked_manual = True
                    if twin.speed_limit:
                        dev.speed_limit = twin.speed_limit
                    db.commit()
                    log_event(db, "device_maybe_same",
                              f"Похоже, «{dev.name}» ({mac}) — это снова "
                              f"«{twin.name}» ({twin.mac}): совпадает имя хоста.")
            devices.append(dev)
        else:
            if lease["ip"] and dev.ip != lease["ip"]:
                dev.ip = lease["ip"]
                db.commit()
            if hostname and dev.hostname != hostname:
                dev.hostname = hostname
                db.commit()
        _release_stale_ip(db, devices, dev, lease["ip"])
    return devices


def _desired_state(
    db: Session,
    devices: list[Device],
    now: datetime | None = None,
    self_ips: set[str] | None = None,
) -> dict:
    """What the router and AdGuard should hold for these devices at `now`: it only reads the
    database and computes, so a test can ask about Sunday 21:31 without touching a clock or
    the network. reconcile() passes the real time and the Pi's own addresses."""
    now = now or datetime.now()
    rules = list(db.scalars(select(Rule)))
    policies = {p.group: p for p in db.scalars(select(GroupPolicy))}

    active_group_blocks = set()
    active_device_blocks = set()
    active_person_blocks = set()
    for r in rules:
        if rule_is_active(r, now):
            if r.target_type == "group":
                active_group_blocks.add(r.target)
            elif r.target_type == "person":
                active_person_blocks.add(str(r.target))
            else:
                active_device_blocks.add(str(r.target))
    # One-off pauses sit on top of schedules; a parent-approved window lets one
    # person through them, so they are kept apart from the rule blocks.
    pauses = pause_state.device_pauses(db, devices, now)

    lists: dict[str, set[str]] = {name: set() for name in GROUP_ADDRESS_LISTS.values()}
    lists["hs-blocked"] = set()
    lists["hs-managed"] = set()
    lists["hs-doh"] = set(DOH_SERVER_IPS)
    quota_blocked: dict[str, Device] = {}  # ip -> устройство с исчерпанной интернет-квотой
    queues: dict[str, str] = {}
    ag_clients: dict[str, dict] = {}
    ag_client_ips: set[str] = set()

    quota_spent = quota.exhausted(db, devices, now)  # {device_id: категории}
    # A parent's grant during a pause opens a window (services/time_grants.py): for its minutes
    # the limits used up when it opened let the person through as well, or "+15 min" would open
    # nothing; a limit that runs out during the window still holds.
    windows = unlock.open_windows(db, now)
    self_ips = get_self_ips() if self_ips is None else self_ips
    for dev in devices:
        if not dev.ip or dev.ip in self_ips or dev.kind == "infra":
            continue  # the network's own equipment is never a client, whatever its flags say
        group = dev.group
        spent = quota_spent.get(dev.id, set())
        window = windows.get(dev.person_id) if dev.person_id is not None else None
        if window is not None:
            spent = {category for category in spent if not window.lets_through_limit(category)}
        if group in GROUP_ADDRESS_LISTS:
            lists[GROUP_ADDRESS_LISTS[group]].add(dev.ip)
        paused = dev.id in pauses and pauses[dev.id].holds
        blocked = (
            paused
            or dev.blocked_manual
            or group in active_group_blocks
            or (dev.person_id is not None and str(dev.person_id) in active_person_blocks)
            or str(dev.id) in active_device_blocks
            or (group == "unknown" and settings.block_unknown)
            or "internet" in spent  # квота на интернет исчерпана — до полуночи
        )
        if blocked:
            lists["hs-blocked"].add(dev.ip)
            # Причина известна: квота — reconcile оформит отдельное событие для бота. Under a
            # pause the pause is the reason: a grant's window closing is not "the limit ran out".
            if "internet" in spent and not paused:
                quota_blocked[dev.ip] = dev
        # Управляемые: все, кроме взрослых без ограничений (им — fasttrack)
        if group != "adult" or dev.speed_limit or blocked:
            lists["hs-managed"].add(dev.ip)
        if dev.speed_limit and mikrotik.valid_speed_limit(dev.speed_limit):
            queues[dev.ip] = dev.speed_limit

        policy = policies.get(group)
        services: list[str] = []
        safe_search = bool(policy.safe_search) if policy else False
        if policy:
            for cat in policy.blocked_services.split(","):
                if cat.strip() in SERVICE_CATEGORIES:
                    services += SERVICE_CATEGORIES[cat.strip()]["services"]
        for cat in sorted(spent - {"internet"}):  # исчерпанные категории-квоты
            if cat in SERVICE_CATEGORIES:
                services += SERVICE_CATEGORIES[cat]["services"]
        if services or safe_search:
            # Страховка от дублей IP (AdGuard отвергает клиентов с одинаковым
            # ids). Нормально конфликт разруливает _release_stale_ip; сюда
            # попадаем только в окно между тиками или при ручной правке базы.
            if dev.ip in ag_client_ips:
                log.warning("дубль IP %s: клиент AdGuard для «%s» (%s) пропущен",
                            dev.ip, dev.name, dev.mac)
            else:
                ag_client_ips.add(dev.ip)
                ag_clients[f"hs-{dev.mac.lower().replace(':', '')}"] = {
                    "ip": dev.ip,
                    "blocked_services": sorted(set(services)),
                    "safe_search": safe_search,
                }

    return {"lists": lists, "queues": queues, "ag_clients": ag_clients,
            "quota_blocked": quota_blocked}


def reconcile(db: Session) -> dict:
    """Полный цикл: обнаружить устройства, применить состояние. Возвращает
    сводку; ошибки интеграций пишет в журнал, но не роняет планировщик."""
    summary: dict = {"ok": True, "errors": [], "newly_blocked": []}
    quota_blocked: dict[str, Device] = {}
    strays: set[str] = set()  # hand-set addresses behind a repeater, blocked as nobody's
    names: dict[str, str] = {}  # ip -> device name, so a block event says whose internet went off

    # Fail-closed: если не знаем собственный IP, снимается единственная защита
    # малинки от попадания в списки блокировки — лучше НЕ трогать роутер вовсе,
    # чем рискнуть оставить весь дом без DNS. Штатно набор непустой (в нём
    # статический якорь HS_SELF_IPS), так что это страховка на крайний случай.
    self_ips = get_self_ips()
    if not self_ips:
        msg = ("не удалось определить собственный IP малинки — reconcile "
               "пропущен, состояние роутера не тронуто (проверьте HS_SELF_IPS)")
        log.error(msg)
        _log_error_throttled(db, "self_ip", msg)
        summary["ok"] = False
        summary["errors"].append(msg)
        summary["causes"] = ["self_ip"]
        _record_outcome(db, summary)
        return summary

    # The AdGuard step stays under the same lock: two reconciles that both read the clients
    # before either wrote added the same new device twice (AdGuard refused the second,
    # 2026-11-26), and a slower one could write an older state over a newer one.
    with _reconcile_lock():
        try:
            with mikrotik.api_session() as api:
                devices = discover_devices(db, api, mikrotik.get_answering_macs(api))
                live = mikrotik.get_live_arp(api)
                leased = mikrotik.get_bound_leases(api)
                devices = follow_arp(db, devices, live, leased)
                strays, new_strays = stray_addresses(db, live, leased)
                for ip, repeater in sorted(new_strays.items()):
                    # The repeater's address in the text is how the bot finds whom it is about.
                    log_event(
                        db,
                        "stray_address",
                        f"За «{repeater.name}» ({repeater.mac}) отвечает адрес {ip}, заданный "
                        "вручную: интернет для него выключен.",
                    )
                if devices:  # never prune against an empty or unreadable database
                    for mac in mikrotik.prune_pinned_leases(api, set(known_macs(db))):
                        log_event(db, "lease_pruned", f"Снят закреплённый адрес удалённого {mac}")
                mark_seen(db, devices, mikrotik.get_online_ips(api))
                names = {dev.ip: dev.name for dev in devices if dev.ip}
                desired = _desired_state(db, devices, datetime.now(), self_ips)
                quota_blocked = desired["quota_blocked"]
                for list_name in ("hs-blocked", "hs-managed"):  # managed: not fast-tracked
                    desired["lists"].setdefault(list_name, set()).update(strays - self_ips)
                for list_name, ips in desired["lists"].items():
                    added, _removed = mikrotik.address_list_sync(api, list_name, ips)
                    if list_name == "hs-blocked":
                        for ip in added:
                            mikrotik.kill_connections(api, ip)
                            summary["newly_blocked"].append(ip)
                # Очереди скорости отдельно: их сбой не должен останавливать AdGuard
                # и блокировки, которые уже применены выше.
                try:
                    mikrotik.queues_sync(api, desired["queues"])
                except (mikrotik.MikrotikError, ValueError) as e:
                    _fail(db, summary, "queues", f"очереди скорости: {e}")
        except mikrotik.MikrotikError as e:
            _fail(db, summary, "mikrotik", str(e))
            _record_outcome(db, summary)
            return summary  # без роутера состояние AdGuard считать рано
        except Exception as e:  # noqa: BLE001 — любой сбой должен стать видимым, а не тихим
            log.exception("reconcile failed")
            _fail(db, summary, "unexpected", f"{type(e).__name__}: {e}")
            _record_outcome(db, summary)
            return summary

        try:
            adguard.sync_clients(desired["ag_clients"])
        except adguard.AdGuardError as e:
            _fail(db, summary, "adguard", str(e))
    _record_outcome(db, summary)

    # События — только при ПЕРЕХОДЕ в заблокированное состояние (newly_blocked:
    # IP реально добавлен в hs-blocked), иначе бот спамил бы каждый тик.
    for ip in summary["newly_blocked"]:
        dev = quota_blocked.get(ip)
        if dev is not None:
            # MAC в тексте обязателен: notify.py восстанавливает устройство
            # регексом по MAC и вешает кнопку «+30 мин»
            log_event(db, "quota_block",
                      f"Квота на интернет исчерпана: {dev.name} ({dev.mac}, {ip}) — "
                      "доступ выключен до полуночи.")
        elif ip not in strays:  # a stray address has its own event, written when it was found
            who = f"«{names[ip]}» ({ip})" if ip in names else ip
            log_event(db, "block", f"Заблокирован доступ: {who}")
    return summary

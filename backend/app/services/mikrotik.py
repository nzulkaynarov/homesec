"""Обёртка над RouterOS API (librouteros). Все изменения на роутере — только
через этот модуль. Соединение открывается на один сеанс работы (reconcile-тик
или обработку запроса) и закрывается — так не копятся зависшие сессии."""

import logging
import re
import socket
from contextlib import contextmanager
from typing import Any

import librouteros
from librouteros.query import Key

from ..config import settings

log = logging.getLogger("homesec.mikrotik")

API_PORT = 8728


class MikrotikError(Exception):
    pass


def _reachable(host: str, port: int = API_PORT, timeout: float = 1.0) -> bool:
    """Быстрая TCP-проверка перед полным API-сеансом: когда роутер недоступен
    (ещё не в сети), страницы панели не должны висеть на длинном таймауте."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def api_reachable() -> bool:
    """Публичная быстрая проверка доступности роутера (для health-мониторинга)."""
    return _reachable(settings.mikrotik_host)


@contextmanager
def api_session():
    if not _reachable(settings.mikrotik_host):
        raise MikrotikError(f"RouterOS {settings.mikrotik_host}:{API_PORT} недоступен")
    api = None
    try:
        api = librouteros.connect(
            host=settings.mikrotik_host,
            username=settings.mikrotik_user,
            password=settings.mikrotik_password,
            timeout=10,
            # RouterOS 7 хранит UTF-8; по умолчанию librouteros кодирует в ASCII
            # и кириллица в комментариях (имена людей/устройств) роняет запрос.
            encoding="utf-8",
        )
        yield api
    except (OSError, librouteros.exceptions.LibRouterosError) as e:
        raise MikrotikError(f"RouterOS API: {e}") from e
    finally:
        if api is not None:
            try:
                api.close()
            except Exception:
                pass


def get_leases(api) -> list[dict]:
    """DHCP-lease'ы: mac, ip, hostname, динамический/статический, статус."""
    out = []
    for row in api.path("ip", "dhcp-server", "lease"):
        out.append(
            {
                "mac": row.get("mac-address", ""),
                "ip": row.get("address", ""),
                "hostname": row.get("host-name", ""),
                "dynamic": row.get("dynamic", True),
                "status": row.get("status", ""),
                "server": row.get("server", ""),
                "id": row.get(".id"),
            }
        )
    return out


def make_lease_static(api, mac: str, ip: str, comment: str = "") -> None:
    """Закрепляет IP за MAC: удаляет динамический lease и создаёт статический."""
    leases = api.path("ip", "dhcp-server", "lease")
    existing = [row for row in leases if row.get("mac-address", "").upper() == mac.upper()]
    if existing and not existing[0].get("dynamic", False):
        return  # уже статический
    server = existing[0].get("server", "defconf") if existing else "defconf"
    for row in existing:
        leases.remove(row[".id"])
    leases.add(**{
        "mac-address": mac,
        "address": ip,
        "server": server,
        "comment": comment or "hs",
    })


def address_list_get(api, list_name: str) -> dict[str, str]:
    """{ip: .id} для заданного address-list."""
    path = api.path("ip", "firewall", "address-list")
    lst, addr = Key("list"), Key("address")
    result = {}
    for row in path.select(Key(".id"), lst, addr).where(lst == list_name):
        result[row["address"]] = row[".id"]
    return result


def address_list_sync(api, list_name: str, desired: set[str]) -> tuple[set[str], set[str]]:
    """Приводит address-list к desired. Возвращает (added, removed)."""
    current = address_list_get(api, list_name)
    path = api.path("ip", "firewall", "address-list")
    to_add = desired - set(current)
    to_remove = set(current) - desired
    for ip in to_add:
        path.add(list=list_name, address=ip, comment="hs")
    for ip in to_remove:
        path.remove(current[ip])
    return to_add, to_remove


def kill_connections(api, ip: str) -> None:
    """Рвёт активные соединения устройства — блокировка срабатывает мгновенно,
    а не после таймаута установленных сессий."""
    path = api.path("ip", "firewall", "connection")
    src = Key("src-address")
    rows = path.select(Key(".id"), src)
    ids = [row[".id"] for row in rows if row.get("src-address", "").split(":")[0] == ip]
    for cid in ids:
        try:
            path.remove(cid)
        except librouteros.exceptions.LibRouterosError:
            pass  # соединение могло закрыться само


def queues_sync(api, desired: dict[str, str]) -> None:
    """Приводит simple queues к желаемому виду. desired: {ip: "10M/10M"}.
    Управляем только очередями с именем hs-dev-*, чужие не трогаем."""
    path = api.path("queue", "simple")
    current = {}
    for row in path:
        name = row.get("name", "")
        if name.startswith("hs-dev-"):
            current[name] = row
    desired_named = {f"hs-dev-{ip.replace('.', '-')}": (ip, limit) for ip, limit in desired.items()}

    for name, row in current.items():
        if name not in desired_named:
            path.remove(row[".id"])
        elif row.get("max-limit") != _normalize_limit(desired_named[name][1]):
            path.update(**{".id": row[".id"], "max-limit": desired_named[name][1]})
    for name, (ip, limit) in desired_named.items():
        if name not in current:
            path.add(name=name, target=f"{ip}/32", **{"max-limit": limit})


SPEED_LIMIT_RE = re.compile(r"^\d+(\.\d+)?[KMG]?/\d+(\.\d+)?[KMG]?$", re.IGNORECASE)


def valid_speed_limit(limit: str) -> bool:
    """A limit RouterOS accepts, such as 5M/20M (upload/download)."""
    return bool(SPEED_LIMIT_RE.match(limit.strip()))


def _normalize_limit(limit: str) -> str:
    # RouterOS возвращает лимиты в битах: "10M/10M" -> "10000000/10000000"
    def part(p: str) -> str:
        p = p.strip().upper()
        mult = {"K": 1_000, "M": 1_000_000, "G": 1_000_000_000}
        if p and p[-1] in mult:
            return str(int(float(p[:-1]) * mult[p[-1]]))
        return p

    return "/".join(part(p) for p in limit.split("/"))


LIVE_ARP_STATUSES = {"reachable", "delay", "probe"}
DEAD_ARP_STATUSES = {"failed", "incomplete"}


HS_LEASE_PREFIX = "hs"  # make_lease_static's comment marks leases HomeSec pinned


def get_live_arp(api, interface: str = "bridge") -> list[tuple[str, str]]:
    """(ip, MAC) pairs answering on the home bridge right now, whatever DHCP thinks."""
    return [
        (row["address"], row["mac-address"].upper())
        for row in api.path("ip", "arp")
        if row.get("interface") == interface
        and row.get("address")
        and row.get("mac-address")
        and not row.get("invalid", False)
        and row.get("status") in LIVE_ARP_STATUSES
    ]


def get_bound_leases(api) -> dict[str, str]:
    """{ip: MAC} for addresses DHCP has handed out and the device still holds."""
    return {
        lease["ip"]: lease["mac"].upper()
        for lease in get_leases(api)
        if lease["ip"] and lease["mac"] and lease["status"] == "bound"
    }


def prune_pinned_leases(api, keep_macs: set[str]) -> list[str]:
    """Remove leases HomeSec pinned for devices that are gone; returns the MACs.

    A pinned lease outlives the device record, and every lease used to be read
    back as a device, so a deleted phone kept coming back as "new"."""
    leases = api.path("ip", "dhcp-server", "lease")
    removed = []
    for row in list(leases):
        mac = row.get("mac-address", "").upper()
        pinned = not row.get("dynamic", False) and str(row.get("comment", "")).startswith(
            HS_LEASE_PREFIX
        )
        if pinned and mac and mac not in keep_macs:
            leases.remove(row[".id"])
            removed.append(mac)
    return removed


def get_answering_macs(api) -> set[str]:
    """Hardware addresses that answered the router just now, upper case."""
    return {
        row["mac-address"].upper()
        for row in api.path("ip", "arp")
        if row.get("mac-address")
        and not row.get("invalid", False)
        and row.get("status") in LIVE_ARP_STATUSES
    }


def get_online_ips(api) -> set[str]:
    """Addresses present right now; a table row alone proves nothing, RouterOS keeps failed ones.

    A sleeping phone goes stale in ARP yet keeps renewing its DHCP lease, so an active lease
    counts unless the router has just tried the address and got no answer."""
    live, dead = set(), set()
    for row in api.path("ip", "arp"):
        if not row.get("address") or row.get("invalid", False):
            continue
        if row.get("status") in LIVE_ARP_STATUSES:
            live.add(row["address"])
        elif row.get("status") in DEAD_ARP_STATUSES:
            dead.add(row["address"])
    bound = {
        row.get("active-address") or row.get("address")
        for row in api.path("ip", "dhcp-server", "lease")
        if row.get("status") == "bound"
    }
    return live | (bound - dead - {None})


_UPTIME = re.compile(r"(\d+)([wdhms])")
_UNIT_SECONDS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}


def uptime_seconds(text: str) -> int | None:
    """RouterOS uptime such as 1w6d8h9m8s in seconds."""
    parts = _UPTIME.findall(text or "")
    return sum(int(n) * _UNIT_SECONDS[u] for n, u in parts) if parts else None


def _wan_interface(api) -> str | None:
    """The internet port: a member of the WAN interface list, else the default route's port."""
    for row in api.path("interface", "list", "member"):
        if row.get("list") == "WAN":
            return str(row.get("interface"))
    for row in api.path("ip", "route"):
        if row.get("dst-address") == "0.0.0.0/0" and row.get("active"):
            return str(row.get("immediate-gw", "")).partition("%")[2] or None
    return None


def router_stats(api) -> dict[str, Any]:
    """Read-only figures for Home Assistant: the router's own load and its internet port.
    Counters are bytes since the router started; rates are bits per second right now."""
    res: dict[str, Any] = next(iter(api.path("system", "resource")), {})
    wan = _wan_interface(api)
    port: dict[str, Any] = {}
    if wan:
        port = next((r for r in api.path("interface") if r.get("name") == wan), {})
    rate: dict[str, Any] = {}
    if wan:
        rate = next(iter(api("/interface/monitor-traffic", interface=wan, once=True)), {})
    tracking: dict[str, Any] = next(iter(api.path("ip", "firewall", "connection", "tracking")), {})
    return {
        "version": str(res.get("version", "")).split(" ")[0] or None,
        "board": res.get("board-name"),
        "uptime_s": uptime_seconds(str(res.get("uptime", ""))),
        "cpu_load": res.get("cpu-load"),
        "memory_free": res.get("free-memory"),
        "memory_total": res.get("total-memory"),
        "flash_free": res.get("free-hdd-space"),
        "flash_total": res.get("total-hdd-space"),
        "wan": wan,
        "wan_up": bool(port.get("running")) if port else None,
        "rx_bytes": port.get("rx-byte"),
        "tx_bytes": port.get("tx-byte"),
        "rx_bps": rate.get("rx-bits-per-second"),
        "tx_bps": rate.get("tx-bits-per-second"),
        "connections": tracking.get("total-entries"),
    }

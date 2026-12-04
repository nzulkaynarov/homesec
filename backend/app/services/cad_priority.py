"""Who goes first on the PC when it is loaded: Luna's CAD builds or everything else.

The owner chooses in «🖥 Сервер»; the choice lives here on the Pi and travels to the PC in the answer
to Luna's heartbeat, so it reaches the CAD worker within half a minute. The PC only applies it."""

from ..models import kv_get, kv_set

KEY = "cad_priority"
CAD = "cad"  # a CAD build starts at once
OTHERS = "others"  # a CAD build waits until the PC has room
MODES = (CAD, OTHERS)


def get(db) -> str:
    value = kv_get(db, KEY, OTHERS)
    return value if value in MODES else OTHERS


def choose(db, mode: str) -> str:
    """Store the owner's choice; an unknown one is refused, so a stale button changes nothing."""
    if mode not in MODES:
        raise ValueError(f"unknown CAD priority: {mode!r}")
    kv_set(db, KEY, mode)
    return mode

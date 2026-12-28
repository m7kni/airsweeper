"""Format public viewer positions as Cursor on Target 2.0, optionally sending local UDP."""

import json
import re
import socket
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from xml.etree.ElementTree import Element, SubElement, tostring

from airsweeper.config import ConfigError, Viewer
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.webhook import local_endpoint

# These are protocol names, not families. An unfamiliar format stays private.
_TYPES = {
    "ads-b": "a-u-A",
    "aprs": "a-u",  # An APRS station need not be on the ground.
    "rs41": "a-u-A",
    "dfm": "a-u-A",
    "m10": "a-u-A",
    "m20": "a-u-A",
}
_UNKNOWN = "9999999"  # CoT's unknown height or error in metres.


def _coordinate(value: object, limit: int) -> str | None:
    # A bounded comparison also excludes NaN and infinities without coercing text or large ints.
    if isinstance(value, (int, float)) and not isinstance(value, bool) and -limit <= value <= limit:
        return f"{value:.8f}"
    return None


def format_event(item: Mapping[str, object]) -> bytes | None:
    """Return UTF-8 CoT XML for a checked public position frame, or None to withhold it.

    Pass an item from the viewer's JSON export, not raw decoder fields. Only the reported
    position and its time leave that item, with an opaque UID per observation. The event
    expires 60 seconds after the fix, even if viewed or formatted much later. Nothing
    calls this by default, and it opens no connection.
    """
    state, protocol = item.get("state"), item.get("type")
    if (
        state not in ("present", "moved")
        or item.get("kind") != "frame"
        or item.get("call") is not None
        or item.get("checked") != "passed"
        or item.get("encrypted") is not False
        or not isinstance(protocol, str)
        or protocol not in _TYPES
    ):
        return None
    key = item.get("moved_to" if state == "moved" else "key")
    position = item.get("position")
    if (
        not isinstance(key, str)
        or not re.fullmatch(r"[a-f0-9]{64}", key)
        or not isinstance(position, Mapping)
        or position.get("format") != protocol
    ):
        return None
    lat = _coordinate(position.get("latitude"), 90)
    lon = _coordinate(position.get("longitude"), 180)
    time = position.get("time")
    if lat is None or lon is None or not isinstance(time, str) or not time.endswith("Z"):
        return None
    try:
        when = datetime.fromisoformat(time)
        stale = when + timedelta(minutes=1)
    except ValueError, OverflowError:
        return None
    uid = uuid5(NAMESPACE_URL, f"urn:airsweeper:cot:{key}")
    at = stamp(when)
    event = Element(
        "event",
        version="2.0",
        uid=str(uid),
        type=_TYPES[protocol],
        how="m",
        time=at,
        start=at,
        stale=stamp(stale),
    )
    # The export's altitude has no guaranteed datum. Never claim a height above the ellipsoid.
    SubElement(event, "point", lat=lat, lon=lon, hae=_UNKNOWN, ce=_UNKNOWN, le=_UNKNOWN)
    return tostring(event, encoding="utf-8")


def send_export(raw: Viewer, path: Path | None) -> int:
    """Send one datagram per checked public point in a selected, small viewer export."""
    if not raw.cot_positions or not raw.cot_host:
        raise ConfigError("Set viewer.cot_host and explicitly enable viewer.cot_positions first.")
    host, port = local_endpoint(raw.cot_host, raw.cot_port)
    if not path or path.stat().st_size > 32 << 20:
        raise ValueError("Select a viewer JSON export of up to 32 MiB.")
    data = json.loads(path.read_bytes())
    if not (
        isinstance(data, dict)
        and isinstance(data.get("export"), dict)
        and data["export"].get("version") == 1
        and isinstance(data.get("items"), list)
        and all(isinstance(row, dict) for row in data["items"])
    ):
        raise ValueError("Expected a viewer JSON export.")
    count = 0
    with socket.socket(
        socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_DGRAM
    ) as sock:
        sock.settimeout(3)
        for row in data["items"]:
            if event := format_event(row):
                sock.sendto(event, (host, port))
                count += 1
    return count

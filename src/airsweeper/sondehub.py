"""Prepare SondeHub v2 requests from checked sonde positions without doing I/O."""

import gzip
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import batched

from airsweeper import __version__

# A detector's verdict is not a telemetry frame. Match the private reader's
# position envelope and its family-specific integrity check before reading telemetry.
_FAMILIES = {
    "rs41": ("block CRC", "Vaisala", {"RS41", "RS41-SG", "RS41-SGP"}),
    "dfm": ("Hamming", "Graw", {"DFM", "DFM06", "DFM09", "DFM17"}),
    "m10": ("Meteomodem checksum", "Meteomodem", {"M10"}),
    "m20": ("Meteomodem checksum", "Meteomodem", {"M20"}),
}
MODES = tuple(_FAMILIES)
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
type _Telemetry = dict[str, str | int | float | list[float]]


@dataclass(frozen=True, slots=True)
class ReceiverGrid:
    """Explicitly share a receiver position rounded to an angular grid in degrees."""

    latitude: float
    longitude: float
    degrees: float


@dataclass(frozen=True, slots=True)
class Batch:
    """One request body and its frame count. A preview need only show the count."""

    body: bytes = field(repr=False)
    keys: tuple[bytes, ...] = field(repr=False)

    @property
    def frames(self) -> int:
        """Number of telemetry frames in the request."""
        return len(self.keys)

    @property
    def headers(self) -> dict[str, str]:
        """Content headers for the SondeHub v2 telemetry PUT."""
        return {"Content-Type": "application/json", "Content-Encoding": "gzip"}


def _number(value: object, minimum: float, maximum: float) -> bool:
    # Range checks also reject infinities and NaN without converting huge ints.
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and minimum <= value <= maximum
    )


def _coarsen(grid: ReceiverGrid) -> list[float]:
    if not (
        _number(grid.latitude, -90, 90)
        and _number(grid.longitude, -180, 180)
        and _number(grid.degrees, 0.1, 10)
    ):
        raise ValueError("share_location needs valid coordinates and a grid of 0.1 to 10 degrees")

    def nearest(value: float, limit: float) -> float:
        return max(-limit, min(limit, round(round(value / grid.degrees) * grid.degrees, 6)))

    # The third component is fixed, never the receiver's altitude.
    return [nearest(grid.latitude, 90), nearest(grid.longitude, 180), 0.0]


def _utc(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        at = datetime.fromisoformat(value)
        if at.tzinfo is not None:
            return at.astimezone(UTC).isoformat(timespec="microseconds")
    except ValueError, OverflowError:
        return None
    return None


def _clear(row: Mapping[str, object]) -> bool:
    # Decoder JSON may omit these flags or use zero for clear telemetry.
    for name in ("encrypted", "protected"):
        flag = row.get(name, False)
        if flag is not False and not (type(flag) is int and flag == 0):
            return False
    return True


def _frame(row: Mapping[str, object], callsign: str) -> _Telemetry | None:
    mode = row.get("mode")
    if not isinstance(mode, str) or mode not in _FAMILIES:
        return None
    check, manufacturer, subtypes = _FAMILIES[mode]
    if (
        row.get("passed") is not True
        or row.get("check") != check
        or row.get("decoder") not in ("listen_sondes", f"packet-{mode}")
        or row.get("format") != mode
        or row.get("protocol", mode) != mode
        or not _clear(row)
    ):
        return None
    decoded = row.get("decoded")
    if (
        not isinstance(decoded, Mapping)
        or decoded.get("type") != mode
        or decoded.get("position_format") != mode
        or not _clear(decoded)
    ):
        return None
    raw = decoded.get("telemetry")
    if not isinstance(raw, Mapping) or not _clear(raw):
        return None
    subtype, serial, counter = raw.get("type"), raw.get("id"), raw.get("frame")
    if (
        not isinstance(subtype, str)
        or subtype.upper() not in subtypes
        or not isinstance(serial, str)
        or not _LABEL.fullmatch(serial)
        or type(counter) is not int
        or not 0 <= counter < 2**32
    ):
        return None
    lat, lon, alt = raw.get("lat"), raw.get("lon"), raw.get("alt")
    hz = row.get("frequency_hz")
    at, received = _utc(raw.get("datetime")), _utc(row.get("utc"))
    if (
        at is None
        or received is None
        or type(hz) is not int
        or not 0 < hz <= 10**10
        or not _number(lat, -90, 90)
        or not _number(lon, -180, 180)
        or (lat, lon) == (0, 0)
        or raw.get("sats") == 0
        or (lat, lon) != (decoded.get("latitude"), decoded.get("longitude"))
        or (lat, lon) != (row.get("latitude"), row.get("longitude"))
        or not _number(alt, -1000, 100_000)
        or alt != decoded.get("altitude_m")
    ):
        return None
    # Build a new object. Do not forward paths, receiver metadata, raw fields or text.
    return {
        "software_name": "airsweeper",
        "software_version": __version__,
        "uploader_callsign": callsign,
        "time_received": received,
        "datetime": at,
        "manufacturer": manufacturer,
        "type": mode.upper(),
        "subtype": subtype.upper(),
        "serial": serial,
        "frame": counter,
        "lat": lat,
        "lon": lon,
        "alt": alt,
        "frequency": hz / 1_000_000,
    }


def batches(
    rows: Iterable[Mapping[str, object]],
    *,
    enabled: bool = False,
    uploader_callsign: str | None = None,
    share_location: ReceiverGrid | None = None,
    batch_size: int = 100,
    include: Callable[[bytes], bool] | None = None,
) -> Iterator[Batch]:
    """Yield bounded gzip JSON arrays from private listen or harvest position envelopes.

    Disabled does not consume rows. Supply only candidate sonde rows from a trusted store.
    Receiver location is omitted unless share_location is set. No request is sent here.
    Use include to exclude keys acknowledged by the caller's transport.
    """
    if enabled is not True:
        return
    if not isinstance(uploader_callsign, str) or not _LABEL.fullmatch(uploader_callsign):
        raise ValueError("set a public uploader callsign")
    if type(batch_size) is not int or not 1 <= batch_size <= 100:
        raise ValueError("batch_size must be between 1 and 100")
    position = _coarsen(share_location) if share_location is not None else None
    pending: set[bytes] = set()

    def frames(callsign: str):
        for row in rows:
            if (frame := _frame(row, callsign)) is None:
                continue
            identity = [frame[k] for k in ("type", "serial", "frame", "datetime")]
            key = hashlib.sha256(json.dumps(identity).encode()).digest()
            if key in pending or (include is not None and not include(key)):
                continue
            pending.add(key)
            if position is not None:
                frame["uploader_position"] = position
            yield key, frame

    for group in batched(frames(uploader_callsign), batch_size, strict=False):
        keys, payload = zip(*group, strict=True)
        encoded = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
        yield Batch(gzip.compress(encoded, mtime=0), keys)
        pending.clear()

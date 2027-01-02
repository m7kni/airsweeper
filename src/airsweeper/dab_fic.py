"""Mode I Fast Information Channel, ETSI EN 300 401 V2.1.1, clauses 5, 6, 8 and 10 to 14.

Read only the reference and three FIC symbols after one null. Check the
ensemble reference inside FIG 1/0 against FIG 0/0. Names and identifiers
are transient and never become sweep facts, even with content enabled.
"""

from binascii import crc_hqx
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import cache

import numpy as np
from numpy.typing import NDArray
from scipy import fft

from airsweeper.model import FactValue

RATE = 2_048_000
_NULL, _USEFUL, _GUARD = 2656, 2048, 504
_SYMBOL = _USEFUL + _GUARD


@cache
def _carriers() -> NDArray[np.int64]:
    order = []
    value = 0
    for _ in range(2048):
        value = (13 * value + 511) % 2048
        if 256 <= value <= 1792 and value != 1024:
            order.append(value - 1024)
    return np.array(order, np.int64)


FRAME = 196_608  # Mode I, 96 ms
PREFIX = _NULL + 4 * _SYMBOL


def null_offset(iq: NDArray[np.complex64]) -> int | None:
    """Find the quietest null with four whole symbols still to come."""
    stop = iq.size - 4 * _SYMBOL
    if stop < _NULL:
        return None
    energy = np.concatenate(([0.0], np.cumsum(np.abs(iq[:stop]) ** 2, dtype=np.float64)))
    return int(np.argmin(energy[_NULL:] - energy[:-_NULL]))


def has_mode_i_prefix(frame: NDArray[np.complex64]) -> bool:
    """Reject a quiet interval or an unrelated waveform before attempting its FIBs."""
    if frame.size != PREFIX:
        return False
    blank = frame[:_NULL]
    rows = frame[_NULL:].reshape(4, _SYMBOL)
    if np.mean(np.abs(blank) ** 2) >= 0.35 * np.mean(np.abs(rows) ** 2):
        return False
    leading, trailing = rows[:, 64:440], rows[:, _USEFUL + 64 : _USEFUL + 440]
    return abs(complex(np.vdot(leading, trailing))) > 0.6 * float(
        np.linalg.norm(leading) * np.linalg.norm(trailing)
    )


def _symbols(iq: NDArray[np.complex64]) -> NDArray[np.complex64] | None:
    offset = null_offset(iq)
    if offset is None:
        return None
    start = offset + _NULL
    rows = iq[start : start + 4 * _SYMBOL].reshape(4, _SYMBOL)
    # Leave some guard on either side of the transform window. The phase
    # over the useful symbol gives the fractional part of the centre error.
    turn = np.angle(np.vdot(rows[:, 64:440], rows[:, _USEFUL + 64 : _USEFUL + 440]))
    wave = rows * np.exp(-1j * turn * np.arange(rows.size).reshape(rows.shape) / _USEFUL)
    cells = fft.fft(wave[:, _GUARD // 2 : _GUARD // 2 + _USEFUL], axis=1)
    # Locate the empty DC carrier and check the two edges. A wrong integer
    # shift permutes all the soft bits, so only a checked FIB can confirm it.
    power = np.mean(np.abs(cells) ** 2, axis=0)
    offsets = np.arange(-64, 65)
    edge = offsets[:, None] + np.arange(769, 785)
    outside = (power[edge] + power[2 * offsets[:, None] - edge]).sum(axis=1)
    middle = offsets[np.argmin(outside + 4 * power[offsets])]
    tones = cells[:, _carriers() + middle]
    # A whole carrier turns through an integer number of cycles during the
    # useful symbol, but not during its guard. Undo that phase per step.
    rotation = np.exp(-2j * np.pi * middle * _GUARD / _USEFUL)
    return (tones[1:] * tones[:-1].conj() * rotation).astype(np.complex64)


@cache
def _dispersal() -> NDArray[np.uint8]:
    bits = np.ones(9 + 768, np.uint8)
    for i in range(9, bits.size):
        bits[i] = bits[i - 9] ^ bits[i - 5]
    return bits[9:]


def _uncode(steps: NDArray[np.complex64]) -> NDArray[np.uint8]:
    """Four terminated words. PI16, PI15 and the tail omit all fourth outputs."""
    soft = np.stack((steps.real, steps.imag), axis=1).reshape(4, 2304)
    # Punctured outputs are erasures with zero weight. PI15 also drops the
    # third output on every eighth bit of the last three 32-bit sections.
    keep = np.ones((774, 3), bool)
    keep[21 * 32 + 7 : 768 : 8, 2] = False
    keep[768:, 2] = False
    symbols = np.zeros((4, 774, 3), np.float32)
    symbols[:, keep] = soft / max(float(np.mean(np.abs(soft))), 1e-30)

    # Newest bit in the low position. The two predecessor branches have
    # opposite signs on all three generators (every tap includes delay 6).
    states = np.arange(64)
    masks = np.array([0b1101101, 0b1001111, 0b1010011])
    parity = np.bitwise_count(states[:, None] & masks) % 2
    signs = 1 - 2 * parity.astype(np.float32)
    gains = symbols @ signs.T
    metric = np.full((4, 64), -1e9, np.float32)
    metric[:, 0] = 0
    choices = np.empty((774, 4, 64), bool)
    for t in range(774):
        a = metric[:, states >> 1] + gains[:, t]
        b = metric[:, (states >> 1) + 32] - gains[:, t]
        choices[t] = b > a
        metric = np.maximum(a, b)
    data = np.empty((4, 774), np.uint8)
    state = np.zeros(4, np.int64)
    for t in reversed(range(774)):
        data[:, t] = state & 1
        state = (state >> 1) + 32 * choices[t, np.arange(4), state]
    return np.packbits(data[:, :768] ^ _dispersal(), axis=1).reshape(12, 32)


def _groups(block: bytes) -> Iterator[tuple[int, bytes]]:
    pos = 0
    while pos < 30 and block[pos] != 0xFF:
        header = block[pos]
        size = header & 31
        pos += 1
        if not size or pos + size > 30:
            return
        yield header >> 5, block[pos : pos + size]
        pos += size


def _label(group: bytes) -> tuple[int, bytes, bytes] | None:
    """FIG 1/0, 1/1 or 1/5: extension, local reference and 16 label octets.

    Compare references as bytes. Do not turn arbitrary broadcast text into
    strings or retain it in the result. The final two octets are a short-label mask.
    """
    extension = group[0] & 7
    if group[0] & 8 or extension not in (0, 1, 5):  # other ensemble or unsupported format
        return None
    if len(group) != (23 if extension == 5 else 21):
        return None
    return extension, group[1:-18], group[-18:-2]


def subchannels(data: bytes) -> Iterator[dict[str, int]]:
    """FIG 0/1: short UEP table entries or long EEP protection and size."""
    while len(data) >= 3:
        options = data[2]
        row = {"id": data[0] >> 2, "start_cu": (data[0] & 3) << 8 | data[1]}
        if not options & 128:
            if not options & 64 and row["start_cu"] < 864:
                yield row | {"table_index": options & 63}
            data = data[3:]
        elif len(data) >= 4:
            size = (options & 3) << 8 | data[3]
            option = options >> 4 & 7
            if option <= 1 and size and row["start_cu"] + size <= 864:
                yield row | {
                    "option": option,
                    "protection": (options >> 2 & 3) + 1,
                    "size_cu": size,
                }
            data = data[4:]
        else:
            return


def clock(data: bytes) -> str | None:
    """FIG 0/10: UTC clock, with seconds and milliseconds when supplied."""
    if len(data) not in (4, 6):
        return None
    first = int.from_bytes(data[:4], "big")
    mjd, hours, minutes = first >> 14 & 0x1FFFF, first >> 6 & 31, first & 63
    long = bool(first & 0x800)
    if hours >= 24 or minutes >= 60 or long != (len(data) == 6):
        return None
    last = int.from_bytes(data[4:], "big")
    seconds, millis = last >> 10, last & 1023
    if seconds >= 60 or millis >= 1000:
        return None  # an ISO datetime cannot represent a leap second
    date = datetime(1858, 11, 17, tzinfo=UTC)
    return (
        date
        + timedelta(days=mjd, hours=hours, minutes=minutes, seconds=seconds, milliseconds=millis)
    ).isoformat()


def programme_types(data: bytes) -> Iterator[tuple[int, int]]:
    """FIG 0/17: per-service international programme type."""
    while len(data) >= 4:
        flags = data[2]
        pty = 4 if flags & 32 else 3
        size = pty + 1 + bool(flags & 16)
        if len(data) < size:
            return
        yield int.from_bytes(data[:2], "big"), data[pty] & 31
        data = data[size:]


def transmitters(data: bytes) -> Iterator[dict[str, int | float]]:
    """FIG 0/22 main transmitters. Do not infer positions from relative sub-site data."""
    while len(data) >= 6 and not data[0] & 128:
        main_id = data[0] & 127
        lat = int.from_bytes(data[1:3], "big", signed=True) * 16 + (data[5] >> 4)
        lon = int.from_bytes(data[3:5], "big", signed=True) * 16 + (data[5] & 15)
        if main_id < 70:
            yield {
                "main_id": main_id,
                "latitude": lat * (180 / (1 << 20)),
                "longitude": lon * (360 / (1 << 20)),
            }
        data = data[6:]


def services(data: bytes, *, long_sid: bool = False) -> Iterator[dict[str, object]]:
    """FIG 0/2: per-service component list and conditional access identifier."""
    width = 4 if long_sid else 2
    pos = 0
    while pos + width + 1 <= len(data):
        sid = int.from_bytes(data[pos : pos + width], "big")
        pos += width
        ca_id = data[pos] >> 4 & 7
        count = data[pos] & 15
        pos += 1
        components = []
        for _ in range(count):
            if pos + 2 > len(data):
                return
            first, second = data[pos], data[pos + 1]
            pos += 2
            transport = first >> 6 & 3
            primary = bool(second & 2)
            ca = bool(second & 1)
            component: dict[str, object] = {
                "transport": transport,
                "primary": primary,
                "ca": ca,
            }
            if transport in (0, 1):
                component["type"] = first & 0x3F
                component["subchannel_id"] = second >> 2
            elif transport == 3:
                component["scid"] = ((first & 0x3F) << 6) | (second >> 2)
            else:
                continue
            components.append(component)
        yield {
            "service_id": sid,
            "data_service": long_sid,
            "ca_id": ca_id,
            "components": components,
        }


def country_lto(data: bytes) -> dict[str, object] | None:
    """FIG 0/9: ensemble ECC, local time offset and international table."""
    if len(data) < 3:
        return None
    extended = bool(data[0] & 0x80)
    half_hours = data[0] & 0x1F
    lto = -half_hours if data[0] & 0x20 else half_hours
    result: dict[str, object] = {
        "ecc": data[1],
        "lto_half_hours": lto,
        "international_table": data[2],
    }
    if extended:
        service_ecc = []
        pos = 3
        while pos + 2 <= len(data):
            count = data[pos] >> 6
            ecc = data[pos + 1]
            pos += 2
            for _ in range(count):
                if pos + 2 > len(data):
                    break
                service_ecc.append(
                    {"service_id": int.from_bytes(data[pos : pos + 2], "big"), "ecc": ecc}
                )
                pos += 2
        if service_ecc:
            result["service_ecc"] = service_ecc
    return result


def user_applications(data: bytes, *, long_sid: bool = False) -> Iterator[dict[str, object]]:
    """FIG 0/13: user application type and bounded signalling data per service component."""
    width = 4 if long_sid else 2
    pos = 0
    while pos + width + 1 <= len(data):
        sid = int.from_bytes(data[pos : pos + width], "big")
        pos += width
        component = data[pos] >> 4
        count = data[pos] & 15
        pos += 1
        applications = []
        for _ in range(count):
            if pos + 2 > len(data):
                return
            app_type = (data[pos] << 3) | (data[pos + 1] >> 5)
            size = data[pos + 1] & 0x1F
            pos += 2
            if pos + size > len(data):
                return
            applications.append({"type": app_type, "data": data[pos : pos + size].hex()})
            pos += size
        yield {"service_id": sid, "component": component, "applications": applications}


def announcements(data: bytes) -> Iterator[dict[str, object]]:
    """FIG 0/18: announcement support flags and cluster list per service."""
    pos = 0
    while pos + 5 <= len(data):
        sid = int.from_bytes(data[pos : pos + 2], "big")
        flags = int.from_bytes(data[pos + 2 : pos + 4], "big")
        count = data[pos + 4] & 0x1F
        pos += 5
        if pos + count > len(data):
            return
        clusters = list(data[pos : pos + count])
        pos += count
        yield {"service_id": sid, "flags": flags, "clusters": clusters}


def checked_blocks(iq: NDArray[np.complex64]) -> Iterator[bytes]:
    """Yield only FIBs with a passing CRC from one Mode I frame at RATE."""
    steps = _symbols(iq)
    if steps is None:
        return
    for row in _uncode(steps):
        block = row.tobytes()
        if crc_hqx(block[:30], 0xFFFF) ^ 0xFFFF != int.from_bytes(block[30:], "big"):
            continue
        yield block


def read(iq: NDArray[np.complex64]) -> dict[str, FactValue]:
    """Return only checked block and label coverage from a Mode I cut at RATE."""
    checked = 0
    ensembles: set[bytes] = set()
    labels: set[bytes] = set()
    services: set[bytes] = set()
    for block in checked_blocks(iq):
        checked += 1
        for kind, group in _groups(block):
            if kind == 0 and group[0] == 0 and len(group) in (5, 6):
                ensembles.add(group[1:3])
            if kind == 1 and (label := _label(group)) is not None:
                extension, reference, text = label
                if text.strip(b" \x00"):
                    (labels if extension == 0 else services).add(reference)
    if checked < 2:
        return {}
    facts: dict[str, FactValue] = {"fic_blocks": checked}
    if len(ensembles) == 1 and ensembles <= labels:
        facts["ensemble_label"] = "present"
    if services:
        facts["service_labels"] = len(services)
    return facts

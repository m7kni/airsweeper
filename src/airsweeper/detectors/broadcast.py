"""Broadcast FM: the 19 kHz stereo pilot, and RDS on its third harmonic.

Sources: ITU-R BS.450 (pilot at 8 to 10% of 75 kHz deviation) and IEC 62106 / EN 50067 (57 kHz
subcarrier, 1,187.5 bit/s differentially coded biphase symbols, 26-bit blocks whose check word is
mixed with an offset word).

RDS is decoded only after five blocks in sequence with the right offset words. For random bits that
has a chance of 2^-50 at each place it is tried, and it is tried at fewer than 10,000 places.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Literal, TypedDict

import numpy as np
from numpy.typing import NDArray
from scipy import fft, signal

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact, score_count, score_db

PILOT_HZ = 19_000.0
PILOT_DB = 12.0
PILOT_DEVIATION_HZ = (4_000.0, 11_000.0)  # 6 to 7.5 kHz by the standard
QUICK_S = 0.5
RDS_S = 4.0
MIN_RDS_RATE = 120_000
RDS_SPS = 16
CYCLES_A_BIT = 48  # 57 kHz divided by the 1187.5 bit/s clock
RDS_BIT_HZ = 3 * PILOT_HZ / CYCLES_A_BIT
RDS_BAND_HZ = 2_400.0
BLOCK = 26
NEEDED_BLOCKS = 5
MIN_RDS_S = NEEDED_BLOCKS * BLOCK * CYCLES_A_BIT / (3 * PILOT_HZ)
CHECK_POLYNOMIAL = 0x5B9
OFFSETS = (0x0FC, 0x198, 0x168, 0x1B4)  # A, B, C, D
OFFSET_C2 = 0x350
MONO_BAND_HZ = (64_000_000, 108_000_000)
_TMC_AIDS = (0xCD46, 0xCD47)
_RT_PLUS_AIDS = (0x4BD7, 0x4BD8)


def _checks() -> NDArray[np.int64]:
    """What each of the 26 bits adds to the remainder of a block, first bit first."""
    out, value = [], 1
    for _ in range(BLOCK):
        out.append(value)
        value <<= 1
        if value & 0x400:
            value ^= CHECK_POLYNOMIAL
    return np.array(out[::-1], np.int64)


_CHECKS = _checks()


def _start(channel: Channel, seconds: float) -> NDArray[np.complex64]:
    """The longest stretch that is continuous in time, up to a limit."""
    piece = max(channel.pieces, key=lambda s: s.stop - s.start, default=slice(0, 0))
    return channel.iq[piece][: round(seconds * channel.rate_hz)]


def _frequency(iq: NDArray[np.complex64], rate_hz: float) -> NDArray[np.float32]:
    return (np.angle(iq[1:] * np.conj(iq[:-1])) * (rate_hz / (2 * np.pi))).astype(np.float32)


def _aligned_blocks(bits: NDArray[np.uint8]) -> tuple[int, int, list[tuple[int, int]]]:
    """Return the longest run, complete word slots and good blocks on the winning phase."""
    count = bits.size - BLOCK + 1
    if bits.size < BLOCK * NEEDED_BLOCKS:
        return 0, 0, []
    remainder = np.zeros(count, np.int64)
    data = np.zeros(count, np.int64)
    for i in range(BLOCK):
        column = bits[i : i + count].astype(np.int64)
        remainder ^= column * _CHECKS[i]
        if i < 16:
            data = data << 1 | column
    best: tuple[int, int, list[tuple[int, int]]] = (0, 0, [])
    # Each valid word fixes the position of A modulo a group. Keep the
    # complete B, C or D blocks even if their A was before this cut.
    phases: dict[int, list[int]] = {}
    for index, offset in enumerate((*OFFSETS, OFFSET_C2)):
        place = 2 if offset == OFFSET_C2 else index
        for hit in np.flatnonzero(remainder == offset).tolist():
            phase = (hit - place * BLOCK) % (4 * BLOCK)
            phases.setdefault(phase, []).append(hit)
    slots = 0
    for phase, hits in phases.items():
        if len(hits) <= best[0]:
            continue
        hits.sort()
        longest = run = 1
        for i in range(1, len(hits)):
            run = run + 1 if hits[i] - hits[i - 1] == BLOCK else 1
            longest = max(longest, run)
        if (longest, len(hits)) <= best[:2]:
            continue
        found = [((pos - phase) // BLOCK, int(data[pos])) for pos in hits]
        best = (longest, len(hits), found)
        # A phase locates group A modulo 104 bits. B, C or D may be the
        # first whole word in the cut. Neither clipped end is a trial.
        slots = (bits.size - phase % BLOCK) // BLOCK
    return best[0], slots, best[2]


def _station(found: list[tuple[int, int]]) -> str | None:
    """The station name from groups of type 0, when all four parts were received."""
    blocks = dict(found)
    parts: dict[int, str] = {}
    for index, value in found:
        if index % 4 == 1 and value >> 12 == 0 and index + 2 in blocks:
            pair = blocks[index + 2]
            letters = chr(pair >> 8) + chr(pair & 0xFF)
            parts[value & 3] = "".join(c if " " <= c <= "~" else "?" for c in letters)
    return "".join(parts[i] for i in range(4)).strip() if len(parts) == 4 else None


class Service(TypedDict, total=False):
    """Fields from checked RDS groups. No raw blocks or programme samples."""

    pi: str
    pty: int
    af_khz: list[int]
    radiotext: str
    station: str
    ct_utc: str
    ct_local: str
    lto_minutes: int
    tp: bool
    ta: bool
    ms: bool
    di: int
    ecc: int
    pin: dict[str, int]
    ptyn: str
    tmc_id: int
    eon: list[dict[str, object]]
    oda: list[dict[str, object]]
    rt_plus: list[dict[str, object]]
    tmc_alerts: list[dict[str, object]]
    tmc_system: dict[str, object]
    rds2: list[dict[str, object]]
    frame_hex: str


def _letters(raw: bytes) -> str:
    return "".join(chr(c) if 32 <= c <= 126 else "?" for c in raw).rstrip()


def _clock(b: int, c: int, d: int) -> tuple[str, int] | None:
    mjd = (b & 3) << 15 | c >> 1
    hour = (c & 1) << 4 | d >> 12
    minute = d >> 6 & 63
    if hour >= 24 or minute >= 60:
        return None
    date = datetime(1858, 11, 17, tzinfo=UTC)
    stamp = date + timedelta(days=mjd, hours=hour, minutes=minute)
    half_hours = d & 0x1F
    if half_hours > 28:  # 14 hours is the widest local offset in IEC 62106
        return stamp.isoformat(), 0
    offset = -half_hours if d & 0x20 else half_hours
    return stamp.isoformat(), offset * 30


def _group_name(kind: int) -> str:
    return f"{kind >> 1}{'B' if kind & 1 else 'A'}"


def _rt_plus(b: int, c: int, d: int | None) -> dict[str, object]:
    tags = []
    first = ((b & 7) << 3) | ((c >> 13) & 7)
    if first:
        tags.append(
            {"content_type": first, "start": (c >> 7) & 0x3F, "length": ((c >> 1) & 0x3F) + 1}
        )
    if d is not None:
        second = ((c & 1) << 5) | ((d >> 11) & 31)
        if second:
            tags.append(
                {"content_type": second, "start": (d >> 5) & 0x3F, "length": (d & 0x1F) + 1}
            )
    return {
        "item_running": bool(b & 8),
        "item_toggle": int(bool(b & 0x10)),
        "tags": tags,
    }


@dataclass
class _Public:
    """Assemble checked segments from one PI, with no raw block retention."""

    station: dict[int, bytes] = field(default_factory=dict)
    di: dict[int, int] = field(default_factory=dict)
    ptyn: dict[int, bytes] = field(default_factory=dict)
    ptyn_cycle: int | None = None
    eon: dict[int, dict[str, object]] = field(default_factory=dict)
    eon_names: dict[int, dict[int, bytes]] = field(default_factory=dict)
    eon_af: dict[int, set[int]] = field(default_factory=dict)
    eon_af_skip: dict[int, bool] = field(default_factory=dict)
    oda: dict[int, int] = field(default_factory=dict)
    oda_rows: list[dict[str, object]] = field(default_factory=list)
    rt_plus: list[dict[str, object]] = field(default_factory=list)
    tmc_encrypted: bool = False
    tmc_system: dict[str, object] = field(default_factory=dict)
    tmc_alerts: list[dict[str, object]] = field(default_factory=list)

    def _eon(self, pi: int, b: int) -> dict[str, object]:
        other = self.eon.setdefault(pi, {"pi": f"{pi:04X}"})
        other["tp"] = bool(b & 16)
        return other

    def _tmc_alert(self, result: Service, b: int, c: int, d: int) -> None:
        x = b & 31
        if x == 0:
            return
        if x & 0x10:  # tuning information, not a traffic message
            return
        if not x & 8:  # multi-group traffic message
            return
        alert: dict[str, object] = {
            "duration": x & 7,
            "diversion": bool(c & 0x8000),
            "direction": "-" if c & 0x4000 else "+",
            "extent": c >> 11 & 7,
            "event_codes": [c & 0x7FF],
        }
        if self.tmc_encrypted:
            alert["encrypted"] = True
        else:
            alert["location"] = d
        self.tmc_alerts.append(alert)
        result["tmc_alerts"] = list(self.tmc_alerts)

    def add(self, result: Service, b: int, c: int | None, d: int | None) -> None:
        result["tp"] = bool(b & 0x400)
        kind = b >> 11
        if kind in (0, 1):  # 0A and 0B
            result.update(ta=bool(b & 16), ms=bool(b & 8))
            segment = b & 3
            self.di[segment] = b >> 2 & 1
            if d is not None:
                self.station[segment] = d.to_bytes(2)
        elif kind == 2:  # 1A slow labelling, TMC id and PIN
            if c is not None:
                variant = c >> 12 & 7
                if variant == 0:
                    result["ecc"] = c & 255
                elif variant == 1:
                    result["tmc_id"] = c & 0xFFF
            if d is not None:
                day, hour, minute = d >> 11, d >> 6 & 31, d & 63
                if day and hour < 24 and minute < 60:
                    result["pin"] = {"day": day, "hour": hour, "minute": minute}
        elif kind == 6 and c is not None and d is not None:  # 3A ODA identification
            code = b & 31
            self.oda[code] = d
            self.oda_rows.append({"group": _group_name(code), "aid": f"{d:04X}", "message": c})
            result["oda"] = list(self.oda_rows)
            if d in _TMC_AIDS:  # RDS-TMC system group
                variant = c >> 14 & 3
                if variant == 0:
                    ltn = c >> 6 & 0x3F
                    self.tmc_encrypted = ltn == 0
                    self.tmc_system = {
                        "encrypted": self.tmc_encrypted,
                        "is_on_alt_freqs": bool(c & 0x20),
                    }
                    if not self.tmc_encrypted:
                        self.tmc_system["location_table"] = ltn
                elif variant == 1:
                    self.tmc_system.update(service_id=c >> 6 & 0x3F, gap=(3, 5, 8, 11)[c >> 12 & 3])
                elif variant == 2 and c & 0xFF:
                    self.tmc_system["ltecc"] = c & 0xFF
                result["tmc_system"] = dict(self.tmc_system)
        elif kind == 8 and c is not None and d is not None:  # 4A clock time and LTO
            if clock := _clock(b, c, d):
                stamp, lto = clock
                result["ct_utc"] = stamp
                result["lto_minutes"] = lto
                local = datetime.fromisoformat(stamp).astimezone(timezone(timedelta(minutes=lto)))
                result["ct_local"] = local.isoformat()
        elif kind == 16 and c is not None and d is not None:  # 8A TMC user group or ODA
            aid = self.oda.get(kind)
            if aid in _RT_PLUS_AIDS:
                self.rt_plus.append(_rt_plus(b, c, d))
                result["rt_plus"] = list(self.rt_plus)
                return
            # A checked 3A ODA assignment claiming 8A for another application
            # takes precedence over the legacy TMC meaning of the group.
            if aid is not None and aid not in _TMC_AIDS:
                return
            self._tmc_alert(result, b, c, d)
        elif kind == 20 and c is not None and d is not None:  # 10A
            cycle, segment = b & 16, b & 1
            part = c.to_bytes(2) + d.to_bytes(2)
            if cycle != self.ptyn_cycle or self.ptyn.get(segment, part) != part:
                self.ptyn.clear()
            self.ptyn_cycle = cycle
            self.ptyn[segment] = part
        elif kind == 28 and c is not None and d is not None:  # 14A EON
            other = self._eon(d, b)
            variant = b & 15
            if variant < 4:
                self.eon_names.setdefault(d, {})[variant] = c.to_bytes(2)
            elif variant == 4:
                for code in c.to_bytes(2):
                    if self.eon_af_skip.get(d):
                        self.eon_af_skip[d] = False
                    elif code == 250:
                        self.eon_af_skip[d] = True
                    elif 1 <= code <= 204:
                        self.eon_af.setdefault(d, set()).add(87500 + 100 * code)
            elif 5 <= variant <= 9:
                code = c & 0xFF
                if 1 <= code <= 204:
                    other["kilohertz"] = 87500 + 100 * code
            elif variant == 12:
                other["has_linkage"] = bool(c & 0x8000)
                if c & 0x8000 and c & 0xFFF:
                    other["linkage_set"] = c & 0xFFF
            elif variant == 13:
                other.update(pty=c >> 11, ta=bool(c & 1))
            elif variant == 14:
                day, hour, minute = c >> 11, c >> 6 & 31, c & 63
                if day and hour < 24 and minute < 60:
                    other["pin"] = {"day": day, "hour": hour, "minute": minute}
            elif variant == 15:
                other["broadcaster_data"] = f"{c:04X}"
        elif kind == 29 and d is not None:  # 14B EON traffic announcement
            self._eon(d, b)["ta"] = bool(b & 8)
        else:  # announced ODA group (TMC or RT+)
            aid = self.oda.get(kind)
            if aid in _RT_PLUS_AIDS and c is not None:
                self.rt_plus.append(_rt_plus(b, c, d))
                result["rt_plus"] = list(self.rt_plus)
            elif aid in _TMC_AIDS and c is not None and d is not None:
                self._tmc_alert(result, b, c, d)

    def finish(self, result: Service) -> None:
        if len(self.station) == 4:
            result["station"] = _letters(b"".join(self.station[i] for i in range(4)))
        if len(self.di) == 4:
            result["di"] = sum(self.di[i] << (3 - i) for i in range(4))
        if len(self.ptyn) == 2:
            result["ptyn"] = _letters(self.ptyn[0] + self.ptyn[1])
        if self.eon:
            for pi, parts in self.eon_names.items():
                if len(parts) == 4:
                    self.eon[pi]["station"] = _letters(b"".join(parts[i] for i in range(4)))
            for pi, frequencies in self.eon_af.items():
                if pi in self.eon and frequencies:
                    self.eon[pi]["af_khz"] = sorted(frequencies)
            result["eon"] = [self.eon[pi] for pi in sorted(self.eon)]
        if self.tmc_system:
            result["tmc_system"] = dict(self.tmc_system)


def metadata(
    found: list[tuple[int, int]], *, include_text: bool = False, public_fields: bool = True
) -> Service:
    """Read checked IEC 62106 groups. Public fields are on by default; text is separate."""
    blocks = dict(found)
    result: Service = {}
    af: set[int] = set()
    text: dict[int, bytes] = {}
    cycle = None
    skip_pair = False
    public = _Public() if public_fields else None
    for index, pi in found:
        if index % 4 or index + 1 not in blocks:
            continue
        b = blocks[index + 1]
        if result.get("pi") != f"{pi:04X}":
            result = {"pi": f"{pi:04X}"}
            text.clear()
            af.clear()
            skip_pair = False
            if public is not None:
                public = _Public()
        result["pty"] = (b >> 5) & 31
        c, d = blocks.get(index + 2), blocks.get(index + 3)
        if public is not None:
            public.add(result, b, c, d)
        if b >> 11 == 0 and c is not None:
            for code in c.to_bytes(2):
                if skip_pair:
                    skip_pair = False
                elif code == 250:  # following frequency is LF/MF, not VHF
                    skip_pair = True
                elif 1 <= code <= 204:
                    af.add(87500 + 100 * code)
        if not include_text or b >> 12 != 2:
            continue
        short = bool(b & 0x800)
        current = (short, b & 16)
        if current != cycle:
            text.clear()
            cycle = current
        if d is None or (not short and c is None):
            continue
        segment = b & 15
        part = d.to_bytes(2)
        if not short and c is not None:
            part = c.to_bytes(2) + part
        if segment in text and text[segment] != part:
            text.clear()
        text[segment] = part
    if af:
        result["af_khz"] = sorted(af)
    joined = b""
    for i in range(16):
        if i not in text:
            break
        joined += text[i]
    if joined:
        letters = joined.partition(b"\r")[0]
        result["radiotext"] = _letters(letters)
    if public is not None:
        public.finish(result)
    if result:
        # Checked RDS data words in wire order, for replay beside the parsed fields.
        result["frame_hex"] = b"".join(value.to_bytes(2, "big") for _, value in sorted(found)).hex()
    return result


def _rds_bits(
    multiplex: NDArray[np.float32], rate_hz: float, subcarrier_hz: float
) -> NDArray[np.uint8]:
    size = fft.next_fast_len(multiplex.size - 64, real=True)
    size = min(size, multiplex.size)
    spectrum = fft.rfft(multiplex[:size])
    points = round(size * RDS_SPS * RDS_BIT_HZ / rate_hz)
    middle = round(subcarrier_hz * size / rate_hz)
    half = min(points // 2 - 1, round(RDS_BAND_HZ * size / rate_hz))
    part = np.zeros(points, np.complex64)
    part[: half + 1] = spectrum[middle : middle + half + 1]
    part[-half:] = spectrum[middle - half : middle]
    base = fft.ifft(part)
    rate = points * rate_hz / size
    base *= np.exp(
        -2j * np.pi * (subcarrier_hz - middle * rate_hz / size) / rate * np.arange(points)
    )
    # squaring removes the data and leaves a line at twice what is left of the offset
    squared = np.abs(fft.fft(base**2, 4 * points))
    step = rate / (4 * points)
    reach = round(30.0 / step)
    near = np.concatenate([squared[: reach + 1], squared[-reach:]])
    top = int(np.argmax(near))
    offset = (top if top <= reach else top - near.size) * step / 2
    base *= np.exp(-2j * np.pi * offset / rate * np.arange(points))
    kernel = np.concatenate([np.ones(RDS_SPS // 2), -np.ones(RDS_SPS // 2)])
    symbols = signal.oaconvolve(base, kernel, mode="same")
    period = rate / RDS_BIT_HZ
    count = int(points / period) - 1
    at = np.arange(count) * period
    grid = [symbols[np.rint(at + t).astype(int)] for t in range(RDS_SPS)]
    best = max(grid, key=lambda values: float(np.sum(np.abs(values) ** 2)))
    turn = np.exp(-0.5j * np.angle(np.sum(best**2)))
    hard = (np.real(best * turn) > 0).astype(np.uint8)
    return hard[1:] ^ hard[:-1]


def blocks_with_checks(
    iq: NDArray[np.complex64], rate: int, *, stereo: bool = False
) -> tuple[list[tuple[int, int]], tuple[int, int]]:
    """Count one offset check per whole block only when the five-word lock holds."""
    if rate < MIN_RDS_RATE or iq.size < MIN_RDS_S * rate:
        return [], (0, 0)
    multiplex = _frequency(iq, rate)
    if iq.size < 0.2 * rate and abs(np.mean(multiplex)) > 10000:
        return [], (0, 0)
    subcarrier = 3 * PILOT_HZ
    if stereo:  # the subcarrier is locked to the pilot, which is far easier to measure
        size = multiplex.size
        t = np.arange(size) / rate
        tone = multiplex * np.exp(-2j * np.pi * PILOT_HZ * t)
        parts = tone[: size // 20 * 20].reshape(20, -1).mean(axis=1)
        turn = np.angle(np.sum(parts[1:] * np.conj(parts[:-1])))
        subcarrier += 3 * float(turn) / (2 * np.pi) * rate / (size // 20)
    longest, slots, found = _aligned_blocks(_rds_bits(multiplex, rate, subcarrier))
    if longest < NEEDED_BLOCKS:
        return [], (0, 0)
    return found, (len(found), slots - len(found))


def _type_c_group(stream: int, a: int, b: int, c: int, d: int) -> dict[str, object] | None:
    """Decode one checked RDS2 Type C group without retaining file payloads."""
    fid = a >> 14 & 3
    fn = a >> 8 & 0x3F
    row: dict[str, object] = {"stream": stream, "fid": fid, "fn": fn}
    if fid == 0 and fn == 0:
        return None  # tunnelled legacy group, no public metadata here
    if fid == 0 and fn & 0x30 == 0x20:
        segment = ((a & 0x7F) << 8) | (b >> 8)
        row.update(
            pipe=fn & 15,
            toggle=a >> 7 & 1,
            byte_address=segment * 5,
            segment_data=bytes((b & 0xFF, c >> 8, c & 0xFF, d >> 8, d & 0xFF)).hex(),
        )
        return row
    if fid == 1:
        row.update(
            channel=fn,
            app_data=bytes((a & 0xFF, b >> 8, b & 0xFF, c >> 8, c & 0xFF, d >> 8, d & 0xFF)).hex(),
        )
        return row
    if fid == 2 and fn == 0:
        channel = a & 0x3F
        row.update(channel=channel, oda_aid=f"{b:04X}")
        if channel < 16:
            variant = c >> 12
            if variant == 0:
                row["rft_file_info"] = {
                    "has_crc": bool(c & 0x800),
                    "version": c >> 8 & 7,
                    "id": c >> 2 & 0x3F,
                    "size": (c & 3) << 16 | d,
                }
            elif variant == 1:
                row["rft_crc_info"] = {
                    "crc_mode": c >> 9 & 7,
                    "chunk_address": c & 0x1FF,
                    "crc16": d,
                }
            elif variant >= 8:
                row["non_file_oda_data"] = f"{((c & 0xFFF) << 16) | d:07X}"
            elif variant >= 2:
                row["file_oda_data"] = f"{((c & 0xFFF) << 16) | d:07X}"
        return row
    return row


def rds2_streams(
    iq: NDArray[np.complex64], rate: int, *, stereo: bool = False
) -> list[dict[str, object]]:
    """Decode checked RDS2 data streams 1 to 3 from the extra 57 kHz carriers."""
    if rate < MIN_RDS_RATE or iq.size < MIN_RDS_S * rate:
        return []
    multiplex = _frequency(iq, rate)
    subcarrier = 3 * PILOT_HZ
    if stereo:
        size = multiplex.size
        t = np.arange(size) / rate
        tone = multiplex * np.exp(-2j * np.pi * PILOT_HZ * t)
        parts = tone[: size // 20 * 20].reshape(20, -1).mean(axis=1)
        turn = np.angle(np.sum(parts[1:] * np.conj(parts[:-1])))
        subcarrier += 3 * float(turn) / (2 * np.pi) * rate / (size // 20)
    rows: list[dict[str, object]] = []
    for stream, frequency in enumerate((66500.0, 71250.0, 76000.0), start=1):
        if frequency + RDS_BAND_HZ > rate / 2:
            continue
        longest, _, found = _aligned_blocks(_rds_bits(multiplex, rate, frequency))
        if longest < NEEDED_BLOCKS:
            continue
        blocks = dict(found)
        for base in sorted({index for index in blocks if index % 4 == 0}):
            if not all(base + offset in blocks for offset in range(4)):
                continue
            row = _type_c_group(
                stream,
                blocks[base],
                blocks[base + 1],
                blocks[base + 2],
                blocks[base + 3],
            )
            if row is not None:
                rows.append(row)
    return rows


@dataclass
class RdsChecks:
    """One examination's block totals, unavailable below the RDS sample rate."""

    counts: tuple[int, int] | None = None


class BroadcastFm:
    name = "broadcast-fm"
    version = 5
    scope: Literal["channel"] = "channel"
    types = ("wfm", "rds")
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "stereo": Fact(flag=True),
        "deviation": Fact("kHz", 0.0, 200.0),
        "rds_blocks": Fact("blocks", 0, 100_000),
    }

    def wants(self, candidate: Candidate) -> bool:
        return 55_000 <= candidate.width_hz <= 400_000 and candidate.longest_s >= MIN_RDS_S

    def examine(
        self,
        subject: Channel,
        context: Context,
        *,
        service: Service | None = None,
        checks: RdsChecks | None = None,
        public_fields: bool = True,
        include_text: bool = False,
    ) -> Iterable[Evidence]:
        """Supply a service dict for harvest to receive the decoded public fields."""
        rate = subject.rate_hz
        if checks is not None:
            checks.counts = (0, 0) if rate >= MIN_RDS_RATE else None
        iq = _start(subject, QUICK_S)
        if rate < MIN_RDS_RATE or iq.size < MIN_RDS_S * rate:
            return
        multiplex = _frequency(iq, rate)
        # A short, off-centre cut can still contain a valid adjacent programme.
        # Allow 10 kHz carrier error, an empirical attribution tolerance.
        if iq.size < 0.2 * rate and abs(np.mean(multiplex)) > 10000:
            return
        multiplex -= np.median(multiplex)
        size = round(rate / 25)
        freqs, power = signal.welch(multiplex, rate, nperseg=size, scaling="spectrum")
        around = power[(freqs > PILOT_HZ - 1_500) & (freqs < PILOT_HZ + 1_500)]
        near = np.abs(freqs - PILOT_HZ) < 60
        height = float(power[near].max())
        margin = 10 * float(np.log10(height / np.median(around)))
        pilot = float(np.sqrt(2 * height))
        deviation = float(np.percentile(np.abs(multiplex), 99)) / 1000
        stereo = margin >= PILOT_DB and PILOT_DEVIATION_HZ[0] <= pilot <= PILOT_DEVIATION_HZ[1]
        if iq.size < 0.2 * rate:
            # A short pilot alone can leak in from a neighbouring programme.
            if stereo:
                yield from self._rds(subject, stereo, service, checks, public_fields, include_text)
            return
        if stereo and deviation > 100:
            # Wide digital signals can mimic the pilot. Above the mono deviation
            # ceiling, require independent evidence from checked RDS blocks.
            yield from self._rds(subject, stereo, service, checks, public_fields, include_text)
            return
        if stereo:
            yield Evidence(
                "wfm",
                Certainty.MEASURED,
                score_db(margin - PILOT_DB),
                {"stereo": True, "deviation": round(deviation, 1)},
            )
        elif not self._programme(subject, iq, freqs, power, deviation):
            return
        else:
            yield Evidence(
                "wfm",
                Certainty.LIKELY,
                0.0,
                {"stereo": False, "deviation": round(deviation, 1)},
            )
        yield from self._rds(subject, stereo, service, checks, public_fields, include_text)

    def _programme(
        self,
        channel: Channel,
        iq: NDArray[np.complex64],
        freqs: NDArray[np.float64],
        power: NDArray[np.float32],
        deviation_khz: float,
    ) -> bool:
        """Wide FM without a pilot, that carries audio: steady level, and tones that end at 15 kHz."""
        if not MONO_BAND_HZ[0] <= channel.centre_hz <= MONO_BAND_HZ[1]:
            return False
        level = np.abs(iq)
        wobble = float(level.var() - channel.noise_power / 2) / float(level.mean()) ** 2
        low = float(power[(freqs > 50) & (freqs < 5_000)].sum())
        high = float(power[(freqs > 5_000) & (freqs < 15_000)].sum())
        above = float(power[(freqs > 17_000) & (freqs < 27_000)].sum())
        return wobble < 0.06 and 15 <= deviation_khz <= 100 and low > high > 0 and low > 30 * above

    def _rds(
        self,
        channel: Channel,
        stereo: bool,
        service: Service | None,
        checks: RdsChecks | None,
        public_fields: bool,
        include_text: bool = False,
    ) -> Iterable[Evidence]:
        found, counts = blocks_with_checks(_start(channel, RDS_S), channel.rate_hz, stereo=stereo)
        if checks is not None:
            checks.counts = counts
        if not found:
            return
        good = len(found)
        content = []
        info = metadata(
            found,
            include_text=include_text or service is None,
            public_fields=public_fields,
        )
        if service is not None:
            service.update(info)
            streams = rds2_streams(_start(channel, RDS_S), channel.rate_hz, stereo=stereo)
            if streams:
                service["rds2"] = streams
        else:
            # Only the sweep's gated content field carries text. Keep slot zero for the name.
            name = _station(found)
            if name or info:
                content.append(name or "")
        if info and service is None:
            content.extend((f"PI {info['pi']}", f"PTY {info['pty']}"))
            if "af_khz" in info:
                content.append("AF kHz " + ", ".join(map(str, info["af_khz"])))
            if info.get("radiotext"):
                content.append("RadioText " + info["radiotext"])
        yield Evidence(
            "rds",
            Certainty.DECODED,
            score_count(good, NEEDED_BLOCKS),
            {"stereo": stereo, "rds_blocks": good},
            content=tuple(content),
        )


DETECTORS = (BroadcastFm(),)

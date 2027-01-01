"""Empirical two-tone frames shared by listen and the sweep.

Noise model: independent fair sliced chips at each fixed timing. Count all
16 phases even though only the strongest is parsed. Each burst uses one
clock, one tone pair and disjoint millisecond runs with two ms padding on
either side (at most twice the input duration including rounding). For T
seconds summed across all calls, channels, overlaps and pieces, allow
2*T*rate*16 chip positions per mode. No independence between trials needed.

At 9600, either polarity, two alternating starts and up to one error cost
2*2*65/2**64, then exact sync and CRC cost 2**-24. The length determines
one check position. At 15625, either polarity, sync, one fixed chip, 91
valid pairs, two stop chips and CRC cost 2/2**120 per position. Even 1e9
aggregate channel seconds give under 3e-10 combined. Interference and
other transmitters need separate controls.

For 16000 the search already includes both alignments at chip resolution.
The shorter marker fixes 32 chips. At least 48 subsequent pairs, eight CRC
bits and two stop chips give at most 2*14/2**90 per position for two
headers and 14 lengths. Some clean transmissions disagree with this CRC
and are left unnamed. The rule was fixed before a fresh recording in which
every frame with this header passed.
"""

import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage, signal

from airsweeper.framing import burst_edges, crc8, crc16, manchester
from airsweeper.model import Certainty
from airsweeper.packet_protocols import registration

RATES = {"fsk-9600-crc8": 9600, "manchester-15625-crc10": 15625, "manchester-16000-crc8": 16000}
# The wider format has its own slice detector for separated tones.
_RULE = tomllib.loads(
    files("airsweeper").joinpath("data/packets/fsk-24100.toml").read_text(encoding="utf-8")
)
BAUD = _RULE["baud"]
DEVIATION = _RULE["deviation_hz"]
SYNC = "0x" + _RULE["sync"].lower()
_MARKER = np.unpackbits(
    np.frombuffer(bytes.fromhex(_RULE["preamble"] + _RULE["sync"]), np.uint8)
).tobytes()
PACKET_RATES = {**RATES, "fsk-24100": BAUD}
_MEASURED = registration().measured


@dataclass(frozen=True)
class Frame:
    """Keep opaque data separate from the public description."""

    check: str
    sync: str
    size_bits: int
    body: str
    frame_hex: str


def certainty(mode: str) -> Certainty:
    """Use the same promotion decision as packet discovery."""
    return Certainty.MEASURED if mode in _MEASURED else Certainty.DECODED


def _length(bits: NDArray, level: NDArray, end: int) -> Frame | None:
    pre = bits[end - 80 : end - 16]
    errors = np.count_nonzero(pre != np.arange(64) % 2)
    if min(errors, 64 - errors) > 1 or bits.size < end + 8:
        return None
    size = int(np.packbits(bits[end : end + 8])[0]) + 2
    if not 6 <= size <= 62 or bits.size < end + 8 * size:
        return None
    # Count carrier symbols against the sync level, excluding quiet padding.
    on = level[end:] > 0.5 * np.median(level[end - 16 : end])
    if abs(np.count_nonzero(on) - size * 8) > 16:
        return None
    wire = np.packbits(bits[end : end + 8 * size]).tobytes()
    if len(set(wire[1:-1])) > 1 and crc8(wire, 7, 0) == 0:
        return Frame("crc8-0x07", "0x2dd4", size * 8, wire[1:-1].hex(), wire.hex())
    return None


def _stop_present(level: NDArray, index: int) -> bool:
    # Matched filter ringing in quiet padding can slice as a valid stop pair.
    return bool(np.min(level[index : index + 2]) > 0.4 * np.median(level[:index]))


def _fixed(tail: NDArray, level: NDArray) -> Frame | None:
    # Real frames have a structured lead-in immediately before sync, so
    # do not assume an uninterrupted alternating preamble here.
    if tail.size < 185 or tail[0] or tail[183:185].any():
        return None
    bits = manchester(tail[1:183], chip=0)
    if bits.size != 91 or not _stop_present(level, 183):
        return None
    # Include the ten check bits for a zero residue. Do not pad to octets.
    value = 0x3AA
    for bit in bits:
        value = ((value << 1) ^ (0x08F if value >> 9 ^ int(bit) else 0)) & 0x3FF
    if value == 0:
        return Frame(
            "crc10-0x08f",
            "0x54cd",
            91,
            "".join(map(str, bits[:81])),
            np.packbits(bits).tobytes().hex(),
        )
    return None


def _terminated(chips: NDArray, level: NDArray) -> Frame | None:
    # Search at chip resolution, so both Manchester alignments are covered.
    for header in ("0" * 7 + "1" + f"{0x4C:08b}", "1" * 10 + "0" + f"{0xB3:08b}"):
        marker = bytes(int(c) ^ i for c in header for i in (0, 1))
        pos = chips.tobytes().find(marker)
        if pos < 0:
            continue
        start = pos + len(marker) - 16
        tail = chips[start:]
        bits = manchester(tail, chip=0)
        if not 56 <= bits.size <= 160 or bits.size % 8:
            continue
        if tail[2 * bits.size : 2 * bits.size + 2].sum() != 2:
            continue
        if not _stop_present(level[start:], 2 * bits.size):
            continue
        wire = np.packbits(bits).tobytes()
        if crc8(wire[1:], 0x1D, 0xFF) == 0:
            return Frame("crc8-0x1d", f"0x{wire[0]:02x}", bits.size, wire[1:-1].hex(), wire.hex())
    return None


def _sum_crc(bits: NDArray) -> Frame | None:
    # Exact 48-bit prefix and 24 check bits. With both polarities and 16
    # phases, 1e9 aggregate channel seconds cost <= 2*24100*32*1e9/2**72.
    size = 8 * (_RULE["body_octets"] + 3)
    for stream in (bits, 1 - bits):
        data = stream.tobytes()
        pos = data.find(_MARKER)
        while pos >= 0:
            start = pos + len(_MARKER)
            if start + size > bits.size:
                break
            wire = np.packbits(stream[start : start + size]).tobytes()
            if sum(wire[:-3]) % 256 == wire[-3] and crc16(wire, 0x8005, 0xFFFF) == 0:
                return Frame("sum8+crc16-cms", SYNC, size, wire[:-3].hex(), wire.hex())
            pos = data.find(_MARKER, pos + 1)
    return None


def _parse(bits: NDArray, level: NDArray, baud: int) -> Frame | None:
    if baud == BAUD:
        return _sum_crc(bits)
    if baud == 16000:
        return _terminated(bits, level)
    sync = 0x2DD4 if baud == 9600 else 0x54CD
    marker = bytes(map(int, f"{sync:016b}"))
    for stream in (bits, 1 - bits):
        data = stream.tobytes()
        pos = data.find(marker, 64 if baud == 9600 else 0)
        while pos >= 0:
            frame = (
                _length(stream, level, pos + 16)
                if baud == 9600
                else _fixed(stream[pos + 16 :], level[pos + 16 :])
            )
            if frame:
                return frame
            pos = data.find(marker, pos + 1)
    return None


def _burst(z: NDArray, rate: int, baud: int, pad: int) -> Frame | None:
    if baud == BAUD:
        low, high = -DEVIATION, DEVIATION
    elif baud == 9600:
        low, high = -28800, 28800
    else:
        track = np.angle(z[1:] * z[:-1].conj()) * (rate / (2 * np.pi))
        smooth = ndimage.uniform_filter1d(track, round(0.65 * rate / baud))
        low, high = np.percentile(smooth[pad:-pad], [15, 85])
        mid, dev = (high + low) / 2, (high - low) / 2
        if baud == 15625:
            if abs(mid) > 3000 or not 5000 <= dev <= 11000:
                return None
        elif abs(mid) > 7000 or not 6000 <= dev <= 12000:
            return None
    n = np.arange(z.size)
    period = rate / baud
    lo, hi = [
        abs(ndimage.uniform_filter1d(z * np.exp(-2j * np.pi * f / rate * n), round(period)))
        for f in (low, high)
    ]
    # Select timing by energy alone. Never retry a failed check at another phase.
    at = np.arange(0, z.size - 1, period / 16)
    at = at[: at.size // 16 * 16].reshape(-1, 16)
    soft = np.interp(at, n, hi - lo)
    phase = int(abs(soft).mean(axis=0).argmax())
    return _parse((soft[:, phase] > 0).astype(np.uint8), np.interp(at[:, phase], n, hi + lo), baud)


@lru_cache(maxsize=16)
def _filter(rate: int, cutoff: int) -> NDArray:
    return signal.butter(6, cutoff, fs=rate, output="sos").astype(np.float32)


def frames(iq: NDArray, rate: int, mode: str) -> Iterator[tuple[float, Frame]]:
    """Yield one checked frame per burst and its onset in seconds."""
    baud = PACKET_RATES[mode]
    if rate < (96000 if baud in (9600, BAUD) else 50000) or iq.size < 0.008 * rate:
        return
    ms = round(rate / 1000)
    cutoff = {9600: 45000, 15625: 15000, 16000: 22000, BAUD: 48000}[baud]
    x = signal.sosfilt(_filter(rate, cutoff), iq) if rate > 2.25 * cutoff else iq
    p = (abs(x[: x.size // ms * ms].reshape(-1, ms)) ** 2).mean(axis=1)
    floor = max(float(np.percentile(p, 15)), float(p.max()) * 1e-10)
    active = p > 4 * floor
    if not active.any() and floor > 0 and p.size <= 120:
        active = p > floor / 2
    mask = ndimage.binary_closing(np.pad(active, 2), iterations=2)[2:-2]
    minimum = {15625: 25, BAUD: 6}.get(baud, 8)
    for a, b in burst_edges(mask):
        if not minimum <= b - a <= 120:
            continue
        start, stop = max(0, a - 2) * ms, (b + 2) * ms
        if frame := _burst(x[start:stop], rate, baud, 2 * ms):
            yield float(a * ms / rate), frame

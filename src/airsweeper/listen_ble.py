"""Public legacy LE 1M advertisements (Bluetooth Core 5.4, Vol 6, Part B).

Sections 2.1, 2.3, 3.1 and 3.2 specify PHY, advertising PDUs, CRC-24 and
channel whitening; the Bluetooth Core Specification Supplement (CSS) Part A
specifies AD structures (Local Name, Service UUIDs, TX Power, Manufacturer
Specific Data and Encrypted Advertising Data). Connection PDUs and Encrypted
Advertising Data (AD type 0x31) are rejected.

Recording-level false-positive bound (independent noise):
- The 40-bit prefix (0xAA + 0x8E89BED6: 22 ones, 18 zeros) must match all 40
  disjoint 4-sample symbol spans with |bias| <= 0.75 rad and swing > 0.5 rad.
  Even with a data-dependent bias threshold, the order-statistics probability
  is at most 1 / comb(40, 22) = 8.82e-12.
- Allowed undirected/scan-response PDUs (ADV_IND, ADV_NONCONN_IND, SCAN_RSP,
  ADV_SCAN_IND) with reserved header bits clear and length 6..37 pass at most
  320 / 65536 of header pairs; CRC-24 adds 2^-24.
- Across all 3 primary channels at 4 MS/s with up to 3x window overlap, the
  union bound over a 24-hour recording (3.11e12 starting samples) is at most
  8.0e-9 (< 1e-6), so checked advertisements claim ``decoded``.
"""

import math
from uuid import UUID

import numpy as np
from scipy import ndimage

from airsweeper.channel import _to_rate
from airsweeper.detectors.ble_adv import _CHANNELS, _PREFIX, _RATE, _matches

NAME = "ble-adv"
VERSION = 2
MODES = ("ble-adv",)
RATE = 4_000_000
_MAX_BIAS_RAD = 0.75
_PDU_TYPES = {0: "ADV_IND", 2: "ADV_NONCONN_IND", 4: "SCAN_RSP", 6: "ADV_SCAN_IND"}
_UUID_WIDTHS = {2: 2, 3: 2, 4: 4, 5: 4, 6: 16, 7: 16}


def recording_false_positive_bound(seconds: float = 86_400.0) -> float:
    """Upper bound on false passes in noise across all 3 primary channels."""
    positions = len(_CHANNELS) * 3 * RATE * seconds
    prefix_ones = int(np.count_nonzero(_PREFIX > 0))
    p_prefix = 1.0 / math.comb(len(_PREFIX), prefix_ones)
    # Valid (header_byte_0, length_byte) pairs: ADV_IND has 4 valid byte0 values
    # (ChSel, TxAdd); ADV_NONCONN_IND, SCAN_RSP and ADV_SCAN_IND each have 2 (TxAdd).
    p_header = (10 * 32) / 65_536
    return positions * p_prefix * p_header * (2.0**-24)


def _packet(bits, channel):
    # The reflected register starts with the seven bits in reverse order.
    state = 0x40 | channel
    plain = np.empty(len(bits), np.uint8)
    for i, bit in enumerate(bits):
        low = state & 1
        plain[i] = int(bit) ^ low
        state = (state >> 1) ^ (0x44 if low else 0)
    raw = np.packbits(plain, bitorder="little").tobytes()
    kind = raw[0] & 0x0F
    pdu = _PDU_TYPES.get(kind)
    size = raw[1]
    reserved = 0x90 if kind == 0 else 0xB0  # ChSel is defined only on ADV_IND here.
    if pdu is None or raw[0] & reserved or not 6 <= size <= 37:
        return None
    stop = 2 + size
    if len(plain) < 8 * (stop + 3):
        return None
    crc = 0xAAAAAA  # bit reversal of 0x555555 (CRC sent MSB first)
    for bit in plain[: 8 * stop]:
        carry = (crc ^ int(bit)) & 1
        crc = (crc >> 1) ^ (0xDA6000 if carry else 0)
    if crc != int.from_bytes(raw[stop : stop + 3], "little"):
        return None
    return pdu, raw[: stop + 3]


def _local_name(body: bytes) -> str | None:
    if not body:
        return None
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return None
    return text


def _advertisement(pdu, raw, channel) -> dict | None:
    adva = ":".join(f"{byte:02x}" for byte in raw[7:1:-1])
    row: dict = {
        "certainty": "decoded",
        "channel": channel,
        "pdu_type": pdu,
        "adva": adva,
        "tx_address_type": "random" if raw[0] & 0x40 else "public",
        "parties": [{"scheme": "ble-addr", "role": "sender", "value": adva}],
        "frame_hex": raw.hex(),
    }
    data = raw[8:-3]
    pos = 0
    uuids: list[str] = []
    short_name: str | None = None
    complete_name: str | None = None
    while pos < len(data):
        length = data[pos]
        end = pos + 1 + length
        if not length:
            if any(data[pos:]):
                return None
            break
        if end > len(data):
            return None
        kind, body = data[pos + 1], data[pos + 2 : end]
        pos = end
        if kind == 0x31:  # Encrypted Advertising Data (CSS Part A §1.23)
            return None
        if kind in _UUID_WIDTHS:
            width = _UUID_WIDTHS[kind]
            if len(body) % width:
                return None
            for at in range(0, len(body), width):
                chunk = body[at : at + width][::-1]
                uuids.append(str(UUID(bytes=chunk)) if width == 16 else chunk.hex())
        elif kind == 0x08 and short_name is None:
            short_name = _local_name(body)
        elif kind == 0x09 and complete_name is None:
            complete_name = _local_name(body)
        elif kind == 0x0A and len(body) == 1:
            row["tx_power_dbm"] = int.from_bytes(body, signed=True)
        elif kind == 0xFF and len(body) >= 2:
            row.setdefault("manufacturer_id", int.from_bytes(body[:2], "little"))
    if uuids:
        row["service_uuids"] = list(dict.fromkeys(uuids))
    if (name := complete_name or short_name) is not None:
        row["local_name"] = name
    return row


def _edges(iq):
    block = 16  # 8 microseconds at the detector rate
    power = (np.abs(iq[: len(iq) // block * block]) ** 2).reshape(-1, block).mean(axis=1)
    if len(power) < 9:
        return
    # FFT channel banks leave a long, low tail in otherwise silent cuts.
    # Measure the immediate burst above both the floor and its own local tail.
    peak = ndimage.maximum_filter1d(power, size=99)
    hot = power > np.maximum(3 * max(float(np.median(power)), 1e-20), 0.05 * peak)
    for left, right in np.flatnonzero(np.diff(hot, prepend=False, append=False)).reshape(-1, 2):
        if 9 <= right - left <= 49:
            a, b = int(left) * block, int(right) * block
            if _matches(iq[max(0, a - block) : a + 7 * block]):
                yield a, b


def read(iq, rate, mode, *, centre_hz):
    """Read checked, undirected advertisements on the specified primary RF channel."""
    channel = next((ch for ch, hz in _CHANNELS.items() if centre_hz == hz), None)
    if channel is None or mode not in MODES or rate < _RATE:
        raise ValueError("expected a centred BLE primary advertising channel at 2 MS/s or more")
    wave = np.asarray(iq, dtype=np.complex64)
    edges = list(_edges(_to_rate(wave, rate, _RATE)))
    if not edges:
        return
    wave = _to_rate(wave, rate, RATE)
    for left, right in edges:
        edge = left * (RATE // _RATE)
        stop = min(len(wave), right * (RATE // _RATE) + 32)
        # The survey detects power in 8 us blocks. Recover the four sample
        # phases and electrical centre around that edge, using the full prefix.
        start = max(0, edge - 32)
        prefix_at = np.arange(start, min(edge + 65, stop - 4 * len(_PREFIX)))
        at = prefix_at[:, None] + np.arange(len(_PREFIX)) * 4
        phase = np.angle(wave[at + 3] * wave[at].conj())
        high, low = phase[:, _PREFIX > 0].mean(axis=1), phase[:, _PREFIX < 0].mean(axis=1)
        bias, swing = (high + low) / 2, (high - low) / 2
        good = np.flatnonzero(
            ((phase - bias[:, None]) * _PREFIX > 0).all(axis=1)
            & (swing > 0.5)
            & (np.abs(bias) <= _MAX_BIAS_RAD)
        )
        for i in good[np.argsort(-swing[good])]:
            first = int(prefix_at[i])
            at = np.arange(first + 4 * len(_PREFIX), stop - 3, 4)[: 8 * 42]
            if len(at) < 8 * 11:
                continue
            bits = np.angle(wave[at + 3] * wave[at].conj()) > bias[i]
            packet = _packet(bits, channel)
            if packet is None:
                continue
            # Silence must not stand in for the end of a checked packet.
            if np.min(abs(wave[at[: len(packet[1]) * 8] + 1])) < 0.15 * abs(wave[first + 15]):
                continue
            row = _advertisement(*packet, channel)
            if row is not None:
                yield first / RATE, "BLE CRC-24", row
                break

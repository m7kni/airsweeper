"""Public legacy LE 1M advertisements (Bluetooth Core 5.4, Vol 6, Part B).

Sections 2.1, 2.3, 3.1 and 3.2 specify PHY, PDU, CRC and whitening; the
Core Supplement Part A specifies AD elements. No connection or auxiliary PDU
is read. Unknown or opaque AD data never appears in a returned raw frame.
"""

from uuid import UUID

import numpy as np

from airsweeper.channel import _to_rate
from airsweeper.detectors.ble_adv import _CHANNELS, _PREFIX, _RATE, _bursts

NAME = "ble-adv"
VERSION = 1
MODES = ("ble-adv",)
RATE = 4_000_000
_PDU_TYPES = {0: "ADV_IND", 2: "ADV_NONCONN_IND", 6: "ADV_SCAN_IND"}
_UUID_WIDTHS = {2: 2, 3: 2, 4: 4, 5: 4, 6: 16, 7: 16}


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


def _advertisement(pdu, raw, channel) -> dict | None:
    address = raw[2:8][::-1].hex()
    row = {
        "channel": channel,
        "pdu_type": pdu,
        "adva": address,
        "address_type": "random" if raw[0] & 0x40 else "public",
        "parties": [{"scheme": "ble-addr", "role": "sender", "value": address}],
    }
    data = raw[8:-3]
    pos = 0
    uuids: list[str] = []
    public = True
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
        if kind == 0x31:  # Encrypted Advertising Data
            return None
        if kind in _UUID_WIDTHS:
            width = _UUID_WIDTHS[kind]
            if len(body) % width:
                return None
            for at in range(0, len(body), width):
                little = body[at : at + width][::-1]
                uuids.append(str(UUID(bytes=little)) if width == 16 else little.hex())
        elif kind in (8, 9):
            try:
                name = body.decode("utf-8")
            except UnicodeDecodeError:
                return None
            if kind == 9 or "local_name" not in row:
                row["local_name"] = name
        elif kind == 0x0A and len(body) == 1:
            row["tx_power_dbm"] = int.from_bytes(body, signed=True)
        elif kind == 1 and len(body) == 1:
            pass  # GAP Flags
        elif kind == 0xFF and len(body) >= 2:
            row.setdefault("manufacturer_id", int.from_bytes(body[:2], "little"))
            public &= len(body) == 2
        else:
            public = False
    if uuids:
        row["service_uuids"] = list(dict.fromkeys(uuids))
    if public:
        row["frame_hex"] = raw.hex()
    return row


def read(iq, rate, mode, *, centre_hz):
    """Read checked, undirected advertisements on the specified primary RF channel."""
    channel = next((ch for ch, hz in _CHANNELS.items() if centre_hz == hz), None)
    if channel is None or mode not in MODES or rate < _RATE:
        raise ValueError("expected a centred BLE primary advertising channel at 2 MS/s or more")
    wave = np.asarray(iq, dtype=np.complex64)
    spans, _ = _bursts(_to_rate(wave, rate, _RATE))
    if not spans:
        return
    wave = _to_rate(wave, rate, RATE)
    for span in spans:
        edge = round(span.start * RATE)
        stop = min(len(wave), round(span.stop * RATE) + 32)
        # The survey detects power in 8 us blocks. Recover the four sample
        # phases and electrical centre around that edge, using the full prefix.
        start = max(0, edge - 32)
        prefix_at = np.arange(start, min(edge + 65, stop - 4 * len(_PREFIX)))
        at = prefix_at[:, None] + np.arange(len(_PREFIX)) * 4
        phase = np.angle(wave[at + 3] * wave[at].conj())
        high, low = phase[:, _PREFIX > 0].mean(axis=1), phase[:, _PREFIX < 0].mean(axis=1)
        bias, swing = (high + low) / 2, (high - low) / 2
        good = np.flatnonzero(((phase - bias[:, None]) * _PREFIX > 0).all(axis=1) & (swing > 0.5))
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

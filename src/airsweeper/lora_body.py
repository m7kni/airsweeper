"""Explicit LoRa payloads per Xu et al., From Demodulation to Decoding.

Public fields follow Meshtastic RadioInterface.h and LoRaWAN TS001 section 4.
A PHY check says nothing about the application or its authentication.
"""

import re
from binascii import crc_hqx

import numpy as np
from scipy import fft

from airsweeper import listen_aprs, lorawan
from airsweeper.detectors import lora


def _block(lines, rows, reduced):
    values = lines // 4 if reduced else (lines - 1) % (1 << rows)
    gray = values ^ (values >> 1)
    for i in range(rows):
        word = sum(((int(v) >> ((i - j) % rows)) & 1) << j for j, v in enumerate(gray))
        # The 4/7 and 4/8 codes can correct a single error. The shorter
        # codes offer detection only. Leave those data bits for the CRC.
        if len(lines) >= 7:
            masks = (0x17, 0x2E, 0x4B, 0x8D)[: len(lines) - 4]
            syndrome = sum(((word & m).bit_count() & 1) << k for k, m in enumerate(masks))
            columns = (13, 7, 11, 14) if len(lines) == 8 else (5, 7, 3, 6)
            if syndrome in columns:
                word ^= 1 << columns.index(syndrome)
        yield word & 15


def _shape(hit, retry=False):
    """Data symbols, nibbles, rows of the first and later blocks, and the low data rate flag."""
    length, cr, has_crc = hit.header
    sf = hit.factor
    slow = ((1 << sf) / hit.bandwidth_hz > 0.016) != retry
    first = sf - 2 if sf >= 7 else sf
    rows = sf - 2 * slow
    nibbles = 2 * (length + 2 * has_crc)
    blocks = max(0, (5 + nibbles - first + rows - 1) // rows)
    return 8 + blocks * (cr + 4), nibbles, first, rows, slow


def seconds(hit, *, retry=False):
    """From the start of the samples searched to the end of the packet, by its checked header."""
    return (hit.clock[0] + _shape(hit, retry)[0] * (1 << hit.factor)) / hit.bandwidth_hz


def payload(chips, hit, *, rate=None, inverted=False, retry=False, soft=None):
    """Read one LDRO setting. Only inverted LoRaWAN downlinks may omit the PHY CRC (RP002)."""
    if hit.clock is None or hit.header is None:
        return None
    length, _, has_crc = hit.header
    if length < 2 or (not has_crc and (retry or not inverted or hit.sync != lora.LORAWAN_SYNC)):
        return None
    sf = hit.factor
    size = 1 << sf
    count, _, _, _, slow = _shape(hit, retry)
    begin, carrier, frac, half = hit.clock
    begin = 2 * begin + int(half) - (carrier % 2)
    end = begin + 2 * size * count
    if rate is not None:
        chips = lora._chips(chips, rate, 2 * hit.bandwidth_hz, end)
    if end > len(chips):
        return None
    data = chips[begin:end:2]
    if inverted:
        data = data.conj()
    bins = np.arange(size)
    ref = np.exp(
        -1j * np.pi * (bins * bins / size - bins + 2 * (frac + carrier // 2) * bins / size)
    ).astype("c8")
    tones = fft.fft(data.reshape(count, size) * ref, axis=1)
    lines = np.argmax(abs(tones), axis=1)
    body = _decode(lines, hit, retry, soft, tones)
    if body is not None or not has_crc or sf < 11 or retry or slow or soft is not None:
        return body

    # A mistimed chirp has two peaks one bandwidth apart. Fold their
    # powers at two samples per chip, then follow the fractional bin
    # from symbol to symbol. The first eight symbols are 1 modulo 4.
    # One extra CRC trial (at most 3/65536 including the LDRO retry,
    # conditional on a header and uniform random check bytes).
    t = np.arange(2 * size) / 2
    ref = np.exp(-1j * np.pi * (t * t / size - t + 2 * (frac + carrier // 2) * t / size)).astype(
        "c8"
    )
    data = chips[begin:end].reshape(count, 2 * size)
    if inverted:
        data = data.conj()
    # Bound the scratch space for a full-length SF12 packet.
    peaks = np.empty(count)
    for start in range(0, count, 16):
        batch = data[start : start + 16]
        power = abs(fft.fft(batch * ref, n=8 * size, axis=1)) ** 2
        folded = power.reshape(len(batch), 2, -1).sum(axis=1)
        peaks[start : start + 16] = np.argmax(folded, axis=1) / 4
    drift = np.unwrap(peaks % 1, period=1)
    drift += np.rint(np.median((peaks[:8] + 1) % 4 - 2 - drift[:8]))
    corrected = np.rint(peaks - drift).astype(int) % size
    return _decode(corrected, hit, retry, soft, tones)


def _decode(lines, hit, retry, soft, tones):
    length, cr, has_crc = hit.header
    _, nibbles, first, rows, slow = _shape(hit, retry)
    sf = hit.factor
    words = list(_block(lines[:8], first, sf >= 7))[5:]
    if soft is not None and rows == sf == 8 and has_crc:
        extra = soft(tones[8:], cr)
        if extra is None:
            return None
        words.extend(extra)
    else:
        for block in lines[8:].reshape(-1, 4 + cr):
            words.extend(_block(block, rows, slow))
    raw = bytearray(words[i] + 16 * words[i + 1] for i in range(0, nibbles, 2))
    state = 255
    for i in range(length):
        raw[i] ^= state
        state = ((state << 1) & 255) | ((state & 0xB8).bit_count() & 1)
    if not has_crc:
        # TS001 data down, unconfirmed or confirmed. No join or uplink guesses.
        return bytes(raw) if raw[0] in (0x60, 0xA0) else None
    check = crc_hqx(raw[:-4], 0) ^ int.from_bytes(raw[-4:-2], "big")
    if check != int.from_bytes(raw[-2:], "little"):
        return None
    return bytes(raw[:-2])


def _aprs(data):
    # The first colon ends the TNC2 header. The report itself can contain colons.
    header, _, body = data.partition(b":")
    match = re.fullmatch(rb"<\xff\x01([A-Z0-9-]{1,9})>([A-Z0-9-]{1,9})(?:,[ -~]+)?", header)
    if not match or not re.fullmatch(rb"[ -~]+", body):
        return None
    source, dest = (v.decode("ascii") for v in match.groups())
    frame = data.hex()
    item = {
        "network": "lora-aprs",
        "body_hex": frame,  # Historical reader field.
        "frame_hex": frame,
        "text": data[3:].decode("ascii"),
        "parties": [
            {"scheme": "callsign", "value": source, "role": "sender"},
            {"scheme": "callsign", "value": dest, "role": "receiver"},
        ],
    }
    if report := listen_aprs.report(body, dest):
        item["report"] = report
        if "latitude" in report and "longitude" in report:
            item.update(
                position_format="aprs", latitude=report["latitude"], longitude=report["longitude"]
            )
    return item


def public(data, sync):
    """Parse open headers and identified clear reports, not protected application bytes."""
    if sync in (None, 0x12) and data.startswith(b"<\xff\x01") and (item := _aprs(data)):
        return item
    if sync == lora.MESHTASTIC_SYNC and len(data) >= 16:
        dest = int.from_bytes(data[:4], "little")
        source = int.from_bytes(data[4:8], "little")
        flags = data[12]
        return {
            "network": "meshtastic",
            "source": source,
            "destination": dest,
            "packet_id": int.from_bytes(data[8:12], "little"),
            "hop_limit": flags & 7,
            "want_ack": bool(flags & 8),
            "via_mqtt": bool(flags & 16),
            "hop_start": flags >> 5,
            "channel_hash": data[13],
            "next_hop": data[14],
            "relay": data[15],
            "parties": [
                {"scheme": "meshtastic", "value": str(v), "role": r}
                for r, v in [("sender", source), ("receiver", dest)]
            ],
        }
    if sync == lora.LORAWAN_SYNC:
        return lorawan.public(data)
    return {}

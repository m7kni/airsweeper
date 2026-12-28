"""Private VDL Mode 2 reader (ICAO Doc 9776, ISO 13239 and ISO 8208).

The sweep reports counts, not bytes. Reuse its differential demodulator,
header code and Reed-Solomon decoder, retaining each checked AVLC frame.
"""

import numpy as np

from airsweeper.detectors import aviation as air
from airsweeper.detectors import hdlc

NAME = "vdl2"
VERSION = 3
MODES = (NAME,)
COUNTED_MODES = frozenset(MODES)
_SPS = 8
_RATE = air.VDL_BAUD * _SPS
_WORD = np.exp(-2j * np.pi * np.r_[0, np.cumsum(air.VDL_UNIQUE)] / 8)


def _starts(iq):
    """Find the 16-symbol word even when a carrier offset rotates every symbol."""
    changes = iq[_SPS:] * iq[:-_SPS].conj()
    size = changes.size - 14 * _SPS
    if size <= 0:
        return
    total = np.zeros(size, complex)
    weight = np.zeros(size)
    for i, turn in enumerate(air.VDL_UNIQUE):
        pair = changes[i * _SPS : i * _SPS + size]
        total += pair * np.exp(-2j * np.pi * turn / 8)
        weight += np.abs(pair)
    score = np.abs(total) / np.maximum(weight, 0.1 * weight.mean() + 1e-20)
    for at in air._peaks(score, air.Vdl2.TRY, 30 * _SPS, 256):
        word = iq[at : at + 16 * _SPS : _SPS] * _WORD
        index = np.arange(16)
        rough = np.angle(total[at])
        residual = np.unwrap(np.angle(word * np.exp(-1j * rough * index)))
        turn = rough + np.polyfit(index, residual, 1)[0]
        match = abs(np.sum(word * np.exp(-1j * turn * index)))
        if match > air.Vdl2.READ * 4 * np.linalg.norm(word):
            yield at, complex(np.exp(1j * turn))


def _avlc(bits, counts):
    """Like hdlc.checked_frames, but see each verdict, including failed FCS."""
    # One byte per bit. Advance by one to recognise flags sharing a zero.
    stream = bits.tobytes()
    flag = b"\0" + b"\1" * 6 + b"\0"
    five = b"\1" * 5
    start = stream.find(flag)
    while start >= 0:
        first = start + len(flag)
        start = stream.find(flag, start + 1)
        if start < 0:
            break
        body = stream[first:start]
        # ISO 13239: a run of five ones must have a stuffed zero of its
        # own. The first zero of the closing flag cannot serve as one.
        if len(body) < 11 * 8 or five + b"\1" in body or body.endswith(five):
            continue
        clear = body.replace(five + b"\0", five)
        if len(clear) < 11 * 8 or len(clear) % 8:
            continue
        data = np.packbits(np.frombuffer(clear, np.uint8), bitorder="little").tobytes()
        passed = hdlc.check_passes(data)
        if counts is not None:
            counts[int(not passed)] += 1
        if passed:
            yield first, data[:-2]


def _frames(samples, step, counts):
    """Deinterleave shortened RS rows and check HDLC within the declared bits."""
    if samples.size <= 9 * _SPS:
        return
    length = air._vdl_header(air._vdl_bits(samples, step, 9, _SPS))
    if length is None:
        return
    octets, sizes, checks = air._vdl_layout(length)
    end = 25 + 8 * (octets + sum(checks))
    if samples.size <= (end + 2) // 3 * _SPS:
        return
    bits = air._vdl_bits(samples, step, (end + 2) // 3, _SPS)
    data = np.packbits(bits[25:end] ^ air._VDL_NOISE[25:end], bitorder="little")
    rows = np.zeros((len(sizes), 255), np.uint8)
    # Data and parity are each sent down columns, omitting unsent octets.
    for offset, widths, chunk in ((0, sizes, data[:octets]), (249, checks, data[octets:])):
        columns, indices = np.nonzero(np.arange(max(widths))[:, None] < widths)
        rows[indices, offset + columns] = chunk
    clear = bytearray()
    for row, size, count in zip(rows, sizes, checks, strict=True):
        code = row.tobytes()
        if count:
            code = air.rs_correct(code, 6, tuple(range(249 + count, 255)))
            if code is None or any(code[size:249]):
                return
        clear.extend(code[:size])
    stream = np.unpackbits(np.frombuffer(clear, np.uint8), bitorder="little")
    yield from _avlc(stream[:length], counts)


def _xid(info):
    """Report parameter identifiers but not the values inside XID groups."""
    if not info.startswith(b"\x82"):
        return None
    groups = []
    pos = 1
    while pos + 3 <= len(info):
        group = info[pos]
        end = pos + 3 + int.from_bytes(info[pos + 1 : pos + 3], "big")
        if end > len(info):
            return None
        pos += 3
        parameters = []
        while pos + 2 <= end:
            parameters.append(info[pos])
            pos += 2 + info[pos + 1]
        if pos != end:
            return None
        groups.append({"group": group, "parameters": parameters})
    return groups if pos == len(info) else None


def _fields(raw):
    # ICAO Doc 9776: destination and source share one HDLC address field.
    # Only the last source octet ends it. Keep both as wire addresses, not ICAO IDs.
    if bytes(b & 1 for b in raw[:8]) != b"\0" * 7 + b"\1":
        return None
    control = raw[8]
    info = raw[9:]
    result = {
        "type": "AVLC",
        "control": control,
        "information_octets": len(info),
        "parties": [
            {"role": "sender", "scheme": "avlc", "value": raw[4:8].hex()},
            {"role": "receiver", "scheme": "avlc", "value": raw[:4].hex()},
        ],
    }
    if control & 0xEF == 0xAF:
        groups = _xid(info)
        if groups:
            result.update(type="XID", groups=groups)
    elif not control & 1:
        result.update(send_sequence=control >> 1 & 7, receive_sequence=control >> 5)
        if info.startswith(b"\xff\xff\x01"):
            result.update(type="ACARS", block_octets=len(info) - 3)
        elif len(info) >= 3 and info[0] & 0x30 == 0x10:
            # ISO 8208 modulo 8. Do not infer an application from opaque data.
            packet = info[2]
            result.update(type="ISO 8208", channel=int.from_bytes(info[:2], "big") & 0xFFF)
            if packet & 1:
                result["packet_type"] = packet
            else:
                result.update(
                    packet_type="data", more=bool(packet & 16), ps=packet >> 1 & 7, pr=packet >> 5
                )
    return result


def read(iq, rate, mode=NAME):
    """Yield seconds, check and private fields for each checked frame in one channel."""
    yield from _events(iq, rate, mode, None)


def read_counted(iq, rate, mode=NAME, **options):
    """Count AVLC FCS verdicts after header and RS recovery, before address validation."""
    counts = [0, 0]
    rows = list(_events(iq, rate, mode, counts, **options))
    return rows, (counts[0], counts[1])


def _events(iq, rate, mode, counts):
    if mode not in MODES or rate < 24000 or iq.ndim != 1:
        raise ValueError("expected one vdl2 channel at 24 kS/s or more")
    # One second of lookahead covers the sweep decoder's longest burst.
    for start in range(0, iq.size, 2 * rate):
        left = max(0, start - rate // 100)
        part = hdlc.to_rate(iq[left : start + 3 * rate], rate, _RATE)
        for at, step in _starts(part):
            if not (start - left) * _RATE <= at * rate < (start + 2 * rate - left) * _RATE:
                continue
            for first, raw in _frames(part[at + 15 * _SPS :], step, counts):
                fields = _fields(raw)
                if fields:
                    # Logical time in the deinterleaved burst, relative to the
                    # last reference symbol, followed by the 25-bit header.
                    delay = left / rate + at / _RATE + (45 + 25 + first) / (3 * air.VDL_BAUD)
                    yield delay, "VDL2 header, RS and AVLC FCS", fields

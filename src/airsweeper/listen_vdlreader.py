"""Private VDL Mode 2 reader (ICAO Doc 9776, ISO 13239 and ISO 8208).

The sweep reports counts, not bytes. Reuse its differential demodulator,
header code and Reed-Solomon decoder, retaining each checked AVLC frame.
"""

import re
from itertools import accumulate

import numpy as np

from airsweeper import listen_acars
from airsweeper.detectors import aviation as air
from airsweeper.detectors import hdlc
from airsweeper.listen_metadata import PacketOnsets, packet_identity, packet_tolerance

NAME = "vdl2"
VERSION = 8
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


def _frequency_hz(value):
    # ICAO Doc 9776: 10 kHz units above 100 MHz, rounded up to the 25 kHz grid.
    hz = (int.from_bytes(value, "big") & 0xFFF) * 10000 + 100000000
    return (hz + 24999) // 25000 * 25000


def _station_parameter(fields, code, value):
    if code in (0x83, 0xC1, 0xC3) and re.fullmatch(rb"(?:[A-Z]{4})+", value):
        airports = [value[i : i + 4].decode("ascii") for i in range(0, len(value), 4)]
        if code == 0x83 and len(airports) == 1:
            fields["destination_airport"] = airports[0]
        elif code in (0xC1, 0xC3):
            key = "airport_coverage" if code == 0xC1 else "nearest_airports"
            fields.setdefault(key, []).extend(airports)
    elif code == 0x40 and len(value) == 2:
        fields["autotune_frequency_hz"] = _frequency_hz(value)
    elif code == 0xC0 and value and len(value) % 6 == 0:
        fields.setdefault("alternate_frequencies_hz", []).extend(
            _frequency_hz(value[i : i + 2]) for i in range(0, len(value), 6)
        )
    elif code == 0xC8 and len(value) == 3:
        packed = int.from_bytes(value, "big")
        lat, lon = (((n ^ 2048) - 2048) / 10 for n in (packed >> 12, packed & 0xFFF))
        if abs(lat) <= 90 and abs(lon) <= 180:
            fields["ground_station_position"] = {"latitude": lat, "longitude": lon}


def _xid(info):
    """Keep the parameter inventory and defined clear VDL-specific values only."""
    if not info.startswith(b"\x82"):
        return None
    groups = []
    fields = {}
    pos = 1
    while pos + 3 <= len(info):
        group = info[pos]
        end = pos + 3 + int.from_bytes(info[pos + 1 : pos + 3], "big")
        if end > len(info):
            return None
        pos += 3
        parameters = []
        while pos + 2 <= end:
            code = info[pos]
            after = pos + 2 + info[pos + 1]
            if after > end:
                return None
            parameters.append(code)
            if group == 0xF0:  # The separate public (HDLC) group has different IDs.
                _station_parameter(fields, code, info[pos + 2 : after])
            pos = after
        if pos != end:
            return None
        groups.append({"group": group, "parameters": parameters})
    return {"groups": groups, **fields} if groups and pos == len(info) else None


def _address(wire):
    # Four 7-bit groups in transmission order. Each octet's low bit is
    # excluded; the leading status bit and three type bits are not ICAO24.
    bits = "".join(f"{octet >> 1:07b}"[::-1] for octet in wire)
    return int(bits[1:4], 2), int(bits[4:], 2)


def _party(role, wire, address):
    kind, number = address
    if kind == 1:
        return {"role": role, "scheme": "icao24", "value": f"{number:06X}"}
    return {"role": role, "scheme": "avlc", "value": wire.hex()}


def _network_header(pdu):
    """Decode complete uncompressed ATN network headers, never their opaque payloads."""
    if len(pdu) < 9 or pdu[2] != 1 or not 9 <= pdu[1] <= len(pdu):
        return None
    pid, header_size = pdu[:2]
    if pid not in (0x81, 0x82):
        return None
    header = pdu[:header_size]
    # ISO 8473/9542 Fletcher checksum. Both zero octets mean not supplied.
    if any(header[7:9]) and (sum(header) % 255 or sum(accumulate(header)) % 255):
        return None
    pdu_type = header[4] & 31
    pos = 9
    for _ in range(2 if pid == 0x81 else 1):
        if pos == header_size or not 1 <= header[pos] <= 20:
            return None
        pos += 1 + header[pos]
        if pos > header_size:
            return None
    if pid == 0x81:
        size = int.from_bytes(header[5:7], "big")
        if size != len(pdu) or (header[4] & 0x80 and pos + 6 > header_size):
            return None
        return {
            "protocol": "CLNP",
            "pdu_type": pdu_type,
            "segment_octets": size,
            "lifetime_s": header[3] / 2,
        }
    if header_size == len(pdu) and pdu_type in (2, 4):
        return {
            "protocol": "ES-IS",
            "pdu_type": pdu_type,
            "holding_time_s": int.from_bytes(header[5:7], "big"),
        }
    return None


def _fields(raw):
    # ICAO Doc 9776: destination and source share one HDLC address field.
    # Only the last source octet ends it.
    if len(raw) < 9 or bytes(b & 1 for b in raw[:8]) != b"\0" * 7 + b"\1":
        return None
    control = raw[8]
    info = raw[9:]
    source, destination = _address(raw[4:8]), _address(raw[:4])
    result = {
        "type": "AVLC",
        "control": control,
        "information_octets": len(info),
        "parties": [
            _party("sender", raw[4:8], source),
            _party("receiver", raw[:4], destination),
        ],
    }
    if not info:
        result["frame_hex"] = raw.hex()
    elif control & 0xEF == 0xAF:
        if xid := _xid(info):
            result.update(xid, type="XID", frame_hex=raw.hex())
            if source[0] in (4, 5) and (fix := xid.get("ground_station_position")):
                result.update(fix, position_format=NAME)
    elif not control & 1:
        result.update(send_sequence=control >> 1 & 7, receive_sequence=control >> 5)
        if info.startswith(b"\xff\xff\x01"):
            result.update(type="ACARS", block_octets=len(info) - 3)
            if info.endswith(b"\x7f") and (block := listen_acars.fields(info[3:-1])):
                result["parties"].extend(block.pop("parties"))
                # A checked link is not a check of an incomplete or opaque block.
                # Squitters deliberately have no replay bytes. Application
                # enrichment may also withhold the outer bytes below.
                if block.pop("frame_hex", None) and not block["more"]:
                    result["frame_hex"] = raw.hex()
                block.pop("layout", None)
                result.update(block)
                if "position_format" in result:
                    result["position_format"] = NAME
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
                if not result["more"] and (network := _network_header(info[3:])):
                    result["atn"] = network
                    if info[3] != 0x81 or not info[7] & 0xC0:
                        result["frame_hex"] = raw.hex()
    return result


def read(iq, rate, mode=NAME, *, partials=False):
    """Yield seconds, check and private fields for each checked frame in one channel."""
    yield from _events(iq, rate, mode, None, partials=partials)


def read_counted(iq, rate, mode=NAME, **options):
    """Count AVLC FCS verdicts after header and RS recovery, before address validation."""
    counts = [0, 0]
    rows = list(_events(iq, rate, mode, counts, **options))
    return rows, (counts[0], counts[1])


def _events(iq, rate, mode, counts, *, partials=False):
    if mode not in MODES or rate < 24000 or iq.ndim != 1:
        raise ValueError("expected one vdl2 channel at 24 kS/s or more")
    # One second of lookahead covers the sweep decoder's longest burst.
    margin = packet_tolerance(_RATE, mode)
    prev_edge = PacketOnsets(margin)
    for start in range(0, iq.size, 2 * rate):
        left = max(0, start - rate // 100)
        part = hdlc.to_rate(iq[left : start + 3 * rate], rate, _RATE)
        first_sample = (start - left) * _RATE / rate
        stop_sample = first_sample + 2 * _RATE
        edge = PacketOnsets(margin)
        for at, step in _starts(part):
            if not (start - left) * _RATE <= at * rate < (start + 2 * rate - left) * _RATE:
                continue
            for first, raw in _frames(part[at + 15 * _SPS :], step, counts):
                fields = _fields(raw)
                if fields:
                    # Logical time in the deinterleaved burst, relative to the
                    # last reference symbol, followed by the 25-bit header.
                    delay = left / rate + at / _RATE + (45 + 25 + first) / (3 * air.VDL_BAUD)
                    check = "VDL2 header, RS and AVLC FCS"
                    if fields["type"] == "ACARS" and "label" in fields:
                        check = listen_acars.enrich(
                            fields, check + " and " + listen_acars.CHECK, NAME
                        )
                    if at - first_sample < margin or stop_sample - at <= margin:
                        key = packet_identity(mode, fields)
                        onset = round(delay * _RATE)
                        if key is not None:
                            if at - first_sample < margin and prev_edge.near(key, onset):
                                if counts is not None:
                                    counts[0] -= 1  # This AVLC check was counted by _avlc.
                                continue
                            if stop_sample - at <= margin:
                                edge.add(key, onset)
                    yield delay, check, fields
                    # Keep a failed inner BCS separate from the checked outer link.
                    if (
                        partials
                        and fields["type"] == "ACARS"
                        and "label" not in fields
                        and raw.endswith(b"\x7f")
                        and (partial := listen_acars.fields(raw[12:-1], partials=True))
                        and "partial_decode" in partial
                    ):
                        yield delay, None, partial
        prev_edge = edge

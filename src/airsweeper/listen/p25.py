"""P25 phase 1 network identifiers and clear TSBKs, TIA-102.BAAA-A and TIA-102.AABC."""

import itertools
from collections.abc import Iterator
from functools import cache

import numpy as np

from airsweeper.detectors import fourfsk as radio
from airsweeper.detectors import trunking

VERSION = 8


def _service(fields: dict) -> None:
    options = fields["service_options"]
    fields.update(
        emergency=bool(options & 0x80),
        protected_voice=bool(options & 0x40),
        duplex=bool(options & 0x20),
        packet_mode=bool(options & 0x10),
        priority=options & 7,
    )


def _parties(fields: dict) -> list[dict]:
    return [
        {"scheme": scheme, "role": role, "value": str(fields[key])}
        for key, scheme, role in (
            ("destination", "p25-radio", "receiver"),
            ("source", "p25-radio", "sender"),
            ("talkgroup", "p25-group", "group"),
            ("system", "p25-system", "network"),
        )
        if key in fields
    ]


def _motorola(fields: dict, raw: bytes, op: int) -> None:
    """Motorola MFID 0x90 TSBKs use their own opcode layouts, never the standard ones."""
    if op in (0, 1):
        groups = [int.from_bytes(raw[i : i + 2]) for i in (2, 4, 6, 8)]
        fields.update(
            message="group-regroup-add" if op == 0 else "group-regroup-delete",
            supergroup=groups[0],
            talkgroups=groups[1:],
            groups=groups,
            group_ids=groups,
        )
    elif op == 2:
        # MOT_GRG_CN_GRANT: service options, channel, supergroup, source address.
        channel = int.from_bytes(raw[3:5])
        talkgroup = int.from_bytes(raw[5:7])
        source = int.from_bytes(raw[7:10])
        fields.update(
            message="group-regroup-channel-grant",
            service_options=raw[2],
            channel=channel,
            talkgroup=talkgroup,
            source=source,
            grants=[
                {
                    "channel": channel,
                    "identifier": channel >> 12,
                    "channel_number": channel & 4095,
                    "talkgroup": talkgroup,
                    "source": source,
                }
            ],
        )
    elif op == 3:
        # MOT_GRG_CN_GRANT_UPDT: two (channel, supergroup) activity pairs.
        grants = []
        for index in (2, 6):
            channel = int.from_bytes(raw[index : index + 2])
            grants.append(
                {
                    "channel": channel,
                    "identifier": channel >> 12,
                    "channel_number": channel & 4095,
                    "talkgroup": int.from_bytes(raw[index + 2 : index + 4]),
                }
            )
        fields.update(message="group-regroup-channel-update", grants=grants)


def _harris(fields: dict, raw: bytes, op: int) -> None:
    """L3Harris MFID 0xA4 TSBKs use their own opcode layouts."""
    if op == 0x30:
        # GRG_EXENC_CMD: group regroup with explicit encryption, not a voice grant.
        fields.update(
            message="group-regroup-explicit-encryption",
            regroup_type=bool(raw[2] & 0x80),
            group=bool(raw[2] & 0x40),
            activate=bool(raw[2] & 0x20),
            sequence=raw[2] & 0x1F,
            supergroup=int.from_bytes(raw[3:5]),
            key_id=int.from_bytes(raw[5:7]),
            algorithm=raw[7],
            target=int.from_bytes(raw[7:10]),
        )


def _standard(fields: dict, raw: bytes, op: int) -> None:
    if op == 0:
        fields.update(
            service_options=raw[2],
            channel=int.from_bytes(raw[3:5]),
            talkgroup=int.from_bytes(raw[5:7]),
            source=int.from_bytes(raw[7:10]),
        )
    elif op == 2:
        fields["grants"] = [
            {
                "channel": int.from_bytes(raw[i : i + 2]),
                "identifier": raw[i] >> 4,
                "channel_number": int.from_bytes(raw[i : i + 2]) & 4095,
                "talkgroup": int.from_bytes(raw[i + 2 : i + 4]),
            }
            for i in (2, 6)
        ]
    elif op == 3:
        fields.update(
            service_options=raw[2],
            reserved=raw[3],
            channel=int.from_bytes(raw[4:6]),
            receive_channel=int.from_bytes(raw[6:8]),
            talkgroup=int.from_bytes(raw[8:10]),
        )
    elif op == 4:
        fields.update(
            channel=int.from_bytes(raw[2:4]),
            destination=int.from_bytes(raw[4:7]),
            source=int.from_bytes(raw[7:10]),
        )
    # Outbound control message layouts, TIA-102.AABC.
    elif op == 0x28:
        fields.update(
            message="group-affiliation-response",
            global_affiliation=bool(raw[2] & 0x80),
            response=raw[2] & 3,
            announcement_group=int.from_bytes(raw[3:5]),
            talkgroup=int.from_bytes(raw[5:7]),
            destination=int.from_bytes(raw[7:10]),
        )
    elif op == 0x29:
        fields.update(
            message="secondary-control-channel-explicit",
            rfss=raw[2],
            site=raw[3],
            channel=int.from_bytes(raw[4:6]),
            receive_channel=int.from_bytes(raw[7:9]),
            service_class=raw[9],
        )
    elif op == 0x2C:
        fields.update(
            message="unit-registration-response",
            response=raw[2] >> 4 & 3,
            system=int.from_bytes(raw[2:4]) & 4095,
            registered_id=int.from_bytes(raw[4:7]),
            destination=int.from_bytes(raw[7:10]),
        )
    elif op == 0x2F:
        network = int.from_bytes(raw[3:7])
        fields.update(
            message="unit-deregistration-acknowledgement",
            wacn=network >> 12,
            system=network & 4095,
            destination=int.from_bytes(raw[7:10]),
        )
    elif op in (0x33, 0x34):
        word = int.from_bytes(raw[2:6])
        code = word >> 24 & 15
        spacing = (word & 1023) * 125
        offset = word >> 10 & 0x3FFF
        fields.update(
            message="identifier-update-tdma" if op == 0x33 else "identifier-update-vhf-uhf",
            identifier=word >> 28,
            measurements=[
                {"name": "spacing", "value": spacing, "unit": "Hz"},
                {"name": "base_frequency", "value": int.from_bytes(raw[6:10]) * 5, "unit": "Hz"},
            ],
        )
        if offset != 0x3FFF:  # All ones means no transmit offset is specified.
            fields["measurements"].append(
                {
                    "name": "transmit_offset",
                    "value": (offset & 8191) * spacing * (1 if offset & 8192 else -1),
                    "unit": "Hz",
                }
            )
        if op == 0x33:
            fields["channel_type"] = code
            if code < 6:
                fields["slots_per_carrier"] = (1, 1, 1, 2, 4, 2)[code]
        else:
            fields["bandwidth_code"] = code
    elif op == 0x38:
        fields.update(
            message="system-service-broadcast",
            available_services=int.from_bytes(raw[3:6]),
            supported_services=int.from_bytes(raw[6:9]),
            request_priority_level=raw[9],
        )
    elif op == 0x39:
        fields.update(
            message="secondary-control-channel",
            rfss=raw[2],
            site=raw[3],
            channels=[
                {
                    "channel": int.from_bytes(raw[i : i + 2]),
                    "identifier": raw[i] >> 4,
                    "channel_number": int.from_bytes(raw[i : i + 2]) & 4095,
                    "service_class": raw[i + 2],
                }
                for i in (4, 7)
            ],
        )
    elif op in (0x3A, 0x3C):
        fields.update(
            lra=raw[2],
            flags=raw[3] >> 4,
            system=int.from_bytes(raw[3:5]) & 4095,
            rfss=raw[5],
            site=raw[6],
            channel=int.from_bytes(raw[7:9]),
            service_class=raw[9],
        )
    elif op == 0x3B:
        fields.update(
            lra=raw[2],
            wacn=int.from_bytes(raw[3:6]) >> 4,
            system=int.from_bytes(raw[5:7]) & 4095,
            channel=int.from_bytes(raw[7:9]),
            service_class=raw[9],
        )
    elif op == 0x3D:
        word = int.from_bytes(raw[2:6])
        spacing = (word & 1023) * 125
        offset = (word >> 10) & 511
        fields.update(
            identifier=word >> 28,
            measurements=[
                {"name": "bandwidth", "value": ((word >> 19) & 511) * 125, "unit": "Hz"},
                {
                    "name": "transmit_offset",
                    "value": (offset & 255) * 250000 * (1 if offset & 256 else -1),
                    "unit": "Hz",
                },
                {"name": "spacing", "value": spacing, "unit": "Hz"},
                {"name": "base_frequency", "value": int.from_bytes(raw[6:10]) * 5, "unit": "Hz"},
            ],
        )


def _fields(raw: bytes) -> dict:
    op = raw[0] & 63
    fields: dict = {
        "type": "tsbk",
        "last": bool(raw[0] & 128),
        "opcode": op,
        "manufacturer": raw[1],
        "frame_hex": raw.hex(),
        "body_hex": raw[2:10].hex(),
    }
    if raw[0] & 0x40:
        fields["protected"] = True
    mfid = raw[1]
    if mfid == 0:
        _standard(fields, raw, op)
    elif mfid == 0x90:
        _motorola(fields, raw, op)
    elif mfid == 0xA4:
        _harris(fields, raw, op)
    if "service_options" in fields:
        _service(fields)
    if "channel" in fields:
        fields.update(identifier=fields["channel"] >> 12, channel_number=fields["channel"] & 4095)
    return fields


def _pdu(symbols: radio.Symbols, hit: radio.Hit, nac: int) -> dict | None:
    """Unconfirmed packet data, TIA-102.BAAA. One header and up to 127 half-rate blocks."""
    raw = bytearray()
    blocks = 0
    for index in range(128):
        at, first = radio.data_symbols(56 + index * 98, 98)
        levels = symbols.read(hit, first, int(at[-1]) + 1)
        if levels is None:
            return None
        bits = trunking.trellis_decode(levels[at])
        raw.extend(np.packbits(bits).tobytes())
        if index == 0:
            if radio.crc16(bits[:80]) ^ 65535 != radio.number(bits[80:]):
                return None
            blocks = raw[6] & 127
            if raw[0] & 0x5F != 0x15 or not blocks or raw[1] & 63 not in (0, 4):
                return None
        if index == blocks:
            break
    crc = 0
    for octet in raw[12:-4]:
        crc ^= octet << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    pad = raw[7] & 31
    offset = raw[9] & 63
    if crc ^ 0xFFFFFFFF != int.from_bytes(raw[-4:]) or pad + offset > blocks * 12 - 4:
        return None
    address = int.from_bytes(raw[3:6])
    outbound = bool(raw[0] & 32)
    return {
        "type": "packet",
        "variant": "unconfirmed",
        "nac": nac,
        "duid": 12,
        "format": raw[0] & 31,
        "acknowledgement": bool(raw[0] & 64),
        "outbound": outbound,
        "sap": raw[1] & 63,
        "manufacturer": raw[2],
        "link_id": address,
        "full_message": bool(raw[6] & 128),
        "blocks": blocks,
        "padding": pad,
        "offset": offset,
        "sequence": raw[8] >> 4 & 7,
        "fragment": raw[8] & 15,
        "resynchronise": bool(raw[8] & 128),
        "frame_hex": raw.hex(),
        "data_hex": raw[12 : len(raw) - 4 - pad].hex(),
        "parties": [
            {
                "scheme": "p25-radio",
                "value": str(address),
                "role": "receiver" if outbound else "sender",
            }
        ],
    }


def frames(bank: radio.Bank, *, partials: bool = False) -> Iterator[tuple[float, dict]]:
    yield from _tdma(bank)
    reading = radio.read_p25(bank, allow_single=True)
    if not reading:
        return
    symbols = bank.symbols(radio.P25)
    for hit, unit in reading.units:
        levels = symbols.read(hit, 24, 33)
        if levels is None or not bank.on_channel(hit, 2500):
            continue
        raw = np.packbits(radio.bits_of_levels(np.delete(levels, 11))).tobytes()
        nid, errors = radio.network_code().nearest(int.from_bytes(raw))
        nac = nid >> 4
        # A lone NID cannot establish a channel. At the fixed block alignment,
        # packets and voice signalling have independent integrity checks.
        if len(reading.units) >= 2:
            yield (
                hit.at / radio.P25.rate,
                {
                    "type": "nid",
                    "nac": nac,
                    "duid": unit,
                    "corrected_bits": errors,
                    "frame_hex": int(radio.network_code().words[nid]).to_bytes(8).hex(),
                },
            )
        if unit == 12 and (packet := _pdu(symbols, hit, nac)):
            yield (hit.at + 57 * radio.P25.sps) / radio.P25.rate, packet
        if unit in (0, 5, 10, 15) and (link := _phase_one(symbols, hit, unit, nac)):
            yield hit.at / radio.P25.rate, link
        if unit != radio.P25_CONTROL or len(reading.units) < 2:
            continue
        for index in range(3):
            at, first = radio.data_symbols(56 + 98 * index, 98)
            levels = symbols.read(hit, first, int(at[-1]) + 1)
            if levels is None:
                break
            bits = trunking.trellis_decode(levels[at])
            if radio.crc16(bits[:80]) ^ 65535 != radio.number(bits[80:]):
                if partials:
                    raw = np.packbits(bits).tobytes()
                    fields = _fields(raw)
                    fields.pop("parties", None)
                    if not fields.get("protected") and not fields.get("encrypted"):
                        fields.update(bytes=list(raw), bytes_hex=raw.hex())
                        yield (
                            (hit.at + first * radio.P25.sps) / radio.P25.rate,
                            {
                                "passed": False,
                                "partial_decode": {
                                    "reason": "check_failed",
                                    "corrected": 0,
                                    "fields": list(fields),
                                },
                                "decoded": fields,
                            },
                        )
                continue
            fields = _fields(np.packbits(bits).tobytes())
            fields.update(nac=nac, duid=unit, block_index=index)
            fields["parties"] = _parties(fields)
            for grant in fields.get("grants", []):
                party = {
                    "scheme": "p25-group",
                    "role": "group",
                    "value": str(grant["talkgroup"]),
                }
                if grant["talkgroup"] and party not in fields["parties"]:
                    fields["parties"].append(party)
            yield (hit.at + first * radio.P25.sps) / radio.P25.rate, fields
            if bits[0]:
                break


def _mul(a: int, b: int) -> int:
    result = 0
    while b:
        if b & 1:
            result ^= a
        b >>= 1
        a = (a << 1) ^ (0x43 if a & 32 else 0)
    return result


@cache
def _rs_generator(checks: int) -> tuple[int, ...]:
    generator = [1]
    root = 1
    for _ in range(checks):
        root = _mul(root, 2)
        generator = [
            a ^ _mul(root, b) for a, b in zip([*generator, 0], [0, *generator], strict=True)
        ]
    return tuple(generator[1:])


def _parity(bits: np.ndarray, size: int, checks: int = 28) -> bool:
    """Check shortened Reed-Solomon words over GF(64), including punctured BBAC-A MACs."""
    generator = _rs_generator(checks)
    words = radio.number(bits.reshape(-1, 6)).tolist()
    parity = [0] * checks
    for word in words[:size]:
        lead = word ^ parity[0]
        parity = [a ^ _mul(lead, b) for a, b in zip([*parity[1:], 0], generator, strict=True)]
    return words[size:] == parity[: len(words) - size]


def _codewords(symbols: radio.Symbols, hit: radio.Hit, unit: int) -> np.ndarray | None:
    def data(start: int, size: int) -> np.ndarray | None:
        at, first = radio.data_symbols(start, size)
        levels = symbols.read(hit, first, int(at[-1]) + 1)
        return radio.bits_of_levels(levels[at]) if levels is not None else None

    if unit in (5, 10):
        # TIA-102.BAAA-A: six sets of four Hamming words between voice frames.
        parts = [data(56 + 144 + 92 * group, 20) for group in range(6)]
        complete = [part for part in parts if part is not None]
        if len(complete) != 6:
            return None
        bits = np.concatenate(complete).reshape(-1, 10)
        code = radio.hamming_10_6()
        size, radius = 6, 1
    else:
        size, radius = (6 if unit == 0 else 12), 2
        raw = data(56, 324 if unit == 0 else 144)
        if raw is None:
            return None
        bits = raw.reshape(-1, size + 12)
        code = radio.golay_24_12()
    # Bound inner correction and still require the exact outer parity. Do not
    # accept a Golay correction into the omitted high bits of a shortened word.
    words = [code.nearest(int(word)) for word in radio.number(bits)]
    if any(errors > radius or word >= (1 << size) for word, errors in words):
        return None
    return (
        (np.array([word for word, _ in words])[:, None] >> np.arange(size - 1, -1, -1)) & 1
    ).ravel()


def _phase_one(symbols: radio.Symbols, hit: radio.Hit, unit: int, nac: int) -> dict | None:
    """Report only verifiable clear Phase 1 signalling, never voice or sync material."""
    sizes = {0: (20, 16, "hdu"), 5: (12, 12, "ldu1"), 10: (16, 8, "ldu2"), 15: (12, 12, "tdulc")}
    size, checks, variant = sizes[unit]
    bits = _codewords(symbols, hit, unit)
    if bits is None or not _parity(bits, size, checks):
        return None
    raw = np.packbits(bits[: size * 6]).tobytes()
    fields = {"type": "link-control", "variant": variant, "phase": 1, "nac": nac, "duid": unit}
    if unit == 0:
        # The HDU format octet carries the voice P-bit beside the header marker.
        if raw[9] not in (0, 0x90, 0xA4) or raw[10] & 0x7B:
            return None
        fields.update(
            message="voice-header",
            manufacturer=raw[9],
            talkgroup=int.from_bytes(raw[13:15]),
        )
        if raw[10] & 0x04:
            fields["protected_voice"] = True
    elif unit == 10:
        if raw[9] != 0x80:
            return None
        fields["message"] = "clear-voice-indication"
    elif unit == 15 and raw[0] & 0x7F == 0x4F:
        # Standard call termination/cancellation has no manufacturer octet.
        fields.update(message="call-termination", opcode=0x0F, source=int.from_bytes(raw[6:9]))
        fields["frame_hex"] = raw.hex()
    else:
        # TIA-102.AABF: explicit standard group and unit voice-channel users.
        opcode = raw[0] & 0x7F
        if opcode not in (0, 3):
            return None
        fields.update(
            opcode=opcode,
            manufacturer=raw[1],
            service_options=raw[2],
            source=int.from_bytes(raw[6:9]),
        )
        if opcode == 0:
            if raw[3] & 1:  # Extended source needs the separate extension message.
                del fields["source"]
            fields.update(message="group-voice-user", talkgroup=int.from_bytes(raw[4:6]))
        else:
            fields.update(message="unit-voice-user", destination=int.from_bytes(raw[3:6]))
        _service(fields)
        if raw[0] & 0x80:
            fields["protected_voice"] = True
        fields["frame_hex"] = raw.hex()
    fields["parties"] = _parties(fields)
    return fields


def _grants(raw: bytes) -> list[dict]:
    """Consecutive complete standard group voice messages. Stop at an unknown length."""
    lengths = {0x40: 9, 0x42: 9, 0x05: 16, 0x25: 15, 0xC3: 8}
    result = []
    while raw and (size := lengths.get(raw[0])) and size <= len(raw):
        op, data, raw = raw[0], raw[1:size], raw[size:]
        if op == 0x42:
            result.extend(
                {"opcode": op, **grant} for grant in _fields(bytes([2, 0]) + data)["grants"]
            )
            continue
        step = 7 if op in (0x25, 0xC3) else 5
        for i in range(0, 5 if op == 0x40 else len(data), step):
            channel = int.from_bytes(data[i + 1 : i + 3])
            item = {
                "opcode": op,
                "service_options": data[i],
                "encrypted": bool(data[i] & 64),
                "channel": channel,
                "identifier": channel >> 12,
                "channel_number": channel & 4095,
                "talkgroup": int.from_bytes(data[i + step - 2 : i + step]),
            }
            if step == 7:
                item["receive_channel"] = int.from_bytes(data[i + 3 : i + 5])
            if op == 0x40:
                item["source"] = int.from_bytes(data[5:8])
            result.append(item)
    return result


def _mac(bits: np.ndarray) -> dict | None:
    duid = int(radio.number(bits[[0, 1, 74, 75, 244, 245, 318, 319]]))
    if duid not in (0xC6, 0xD1, 0xFF):
        return None
    fast = duid == 0xFF
    coded = np.concatenate(
        [bits[2:74], bits[76:138], bits[180 if fast else 138 : 244], bits[246:318]]
    )
    size = 156 if fast else 180
    block = coded[:size]
    if duid == 0xD1:
        if radio.crc16(block[:164]) ^ 65535 != radio.number(block[164:]):
            return None
    else:
        crc = 0
        for bit in block[:-12].tolist():
            crc = ((crc << 1) & 4095) ^ (0x897 if bit ^ (crc >> 11) else 0)
        if crc ^ 4095 != radio.number(block[-12:]):
            return None
    if not _parity(coded, size // 6):
        return None
    raw = np.packbits(block).tobytes()
    op = raw[0] >> 5
    fields: dict = {
        "type": "mac",
        "variant": {0xC6: "sacch", 0xD1: "lcch", 0xFF: "facch"}[duid],
        "duid": duid >> 4,
        "phase": 2,
        "opcode": op,
        "offset": raw[0] >> 2 & 7,
        "reserved": raw[0] & 3,
        "frame_hex": raw.hex(),
        "frame_bits": size,
        "measurements": [{"name": "symbol_rate", "unit": "Bd", "value": 6000}],
    }
    if op == 0 and duid == 0xD1:
        fields["nac"] = int(radio.number(block[152:164]))
    if op == 1:
        if raw[10] != 0x80:
            del fields["frame_hex"]
            fields.update(encrypted=True, payload_skipped=True)
        fields.update(
            algorithm=raw[10],
            key_id=int.from_bytes(raw[11:13]),
            source=int.from_bytes(raw[13:16]),
            talkgroup=int.from_bytes(raw[16:18]),
        )
    elif op in (0, 3, 4, 6):
        fields["message_opcode"] = raw[1]
        end = 18 if fast else 19 if duid == 0xD1 else 21
        if grants := _grants(raw[1:end]):
            fields["grants"] = grants
            if raw[1] == 0x40:
                for key in ("source", "talkgroup", "channel", "service_options", "encrypted"):
                    fields[key] = grants[0][key]
    fields["parties"] = [
        {"role": role, "scheme": scheme, "value": str(fields[k])}
        for k, scheme, role in (
            ("source", "p25-radio", "sender"),
            ("talkgroup", "p25-group", "group"),
        )
        if k in fields
    ]
    for grant in fields.get("grants", []):
        for key, scheme, role in (
            ("source", "p25-radio", "sender"),
            ("talkgroup", "p25-group", "group"),
        ):
            if grant.get(key):
                party = {"role": role, "scheme": scheme, "value": str(grant[key])}
                if party not in fields["parties"]:
                    fields["parties"].append(party)
    return fields


def _tdma(bank: radio.Bank) -> Iterator[tuple[float, dict]]:
    """Use the two adjacent synchronization slots to time the entire four-slot group."""
    wave = radio.P25_TWO
    symbols = bank.symbols(wave)
    slot = 180 * wave.sps
    hits = radio.evenly(symbols.hits(radio.levels_of(radio.P25_TWO_SYNC), 0.83), slot, symbols.sps)
    if len(hits) < 2:
        return
    for a, b in itertools.pairwise(hits):
        if abs(b.at - a.at - slot) > wave.sps or not bank.on_channel(a, 2400):
            continue
        for i in (-2, -1, 0, 1):
            offset = a.at + i * slot
            # Sample the differential phase across a whole symbol at the eye centre.
            for adjustment in (0, -1, 1, -2, 2):
                first = round((offset + 20 * wave.sps) * bank.rate / wave.rate) + adjustment
                if first < 8 or first + 160 * 8 > len(bank.iq):
                    continue
                samples = bank.iq[first - 4 : first + 160 * 8 + 4 : 8]
                if len(samples) != 161:
                    continue
                turn = (
                    samples[1:]
                    * samples[:-1].conj()
                    * np.exp(-2j * np.pi * (a.centre + bank.centre) / 6000)
                )
                levels = np.angle(turn) * 4 / np.pi * np.sign(a.inner)
                if fields := _mac(radio.bits_of_levels(levels)):
                    yield offset / wave.rate, fields
                    break

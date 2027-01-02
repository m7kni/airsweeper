"""NXDN TS 1-A version 2.0, clauses 4.5 and 6.4. FACCH, SACCH and Type D SCCH.

Type C: NXDN TS 1-E, clause 6.4, outbound CAC. Direct frequency numbers require
checked channel access information. Wire fields checked against DVMProject/dvmhost
(common/nxdn) and lwvmobile/dsd-fme (nxdn_element). No inbound access bursts.
"""

from collections.abc import Iterator

import numpy as np

from airsweeper.detectors import fourfsk as radio

VERSION = 9

# Baud, RAN and polarity identify the candidate; each value keeps the sample
# index within the cut, carrier offset in Hz, checked Channel Access Information
# and the in-progress station-ID fragments.
type SiteHistory = dict[tuple[int, int, bool], tuple[int, float, int, dict]]
# A checked site advertisement stays authoritative until a new one arrives or the carrier moves.
SITE_INFO_TTL_S = 30


def _fields(raw: bytes) -> dict | None:
    large = len(raw) == 25
    msg = raw[1:23] if large else raw[:10]
    op = msg[0] & 63
    if not large and op in (0x10, 0x08):
        # Neither message establishes a pair of parties.
        return {
            "type": "idle" if op == 0x10 else "tx-release",
            "opcode": op,
            "variant": "facch1",
            "frame_bits": 92,
            "frame_hex": raw.hex(),
        }
    labels = {
        1: "voice-call",
        0x30: "status-inquiry",
        0x31: "status-answer",
        0x32: "status",
        0x33: "status-response",
        0x38: "short-data-header",
    }
    if large:
        labels[9] = "data-header"
    if op not in labels:
        return None
    source = int.from_bytes(msg[3:5])
    target = int.from_bytes(msg[5:7])
    kind = msg[2] >> 5
    fields: dict = {
        "type": labels[op],
        "opcode": op,
        "flags": msg[0] >> 6,
        "cc_option": msg[1],
        "call_type": kind,
        "option": msg[2] & 31,
        "source": source,
        "destination": target,
        "frame_hex": raw.hex(),
        "frame_bits": 199 if large else 92,
        "variant": "facch2" if large else "facch1",
        "parties": [
            {"scheme": "nxdn-radio", "role": "sender", "value": str(source)},
            {
                "scheme": "nxdn-group" if kind == 1 else "nxdn-radio",
                "role": "receiver",
                "value": str(target),
            },
        ],
    }
    if large:
        fields.update(ran=raw[0] & 63, structure=raw[0] >> 6)
    if op in (0x31, 0x32):
        fields["status"] = msg[8]
    if op in (0x31, 0x33):
        fields["cause"] = msg[7]
    if op in (1, 9, 0x38):
        fields.update(cipher_type=msg[7] >> 6, key_id=msg[7] & 63)
        if fields["cipher_type"] == 1:
            fields.update(protection="scrambled", encrypted=False)
        elif fields["cipher_type"]:
            fields.update(protection="encrypted", encrypted=True)
    if op == 9:
        fields["tx_fragment"] = int.from_bytes(msg[9:11]) & 511
    if op in (9, 0x38):
        fields["encrypted"] = fields["cipher_type"] >= 2
        fields.update(
            confirmed=bool(msg[8] & 128),
            selective_retry=bool(msg[8] & 32),
            blocks=msg[8] & 15,
            padding=msg[9] >> 3,
            start_fragment=bool(msg[9] & 4),
            circulate=bool(msg[9] & 2),
        )
    if fields.get("encrypted"):
        fields["header_hex"] = fields.pop("frame_hex")
        fields["header_only"] = True
    return fields


def _cac(raw: bytes, *, channel_access: int = 0) -> dict | None:
    # The first octet carries the structure and RAN. Only single messages
    # have an unambiguous 144-bit body in this reader.
    if raw[0] >> 6 not in (0, 2):
        return None
    msg = raw[1:19]
    op = msg[0] & 63
    row: dict = {
        "variant": "cac",
        "opcode": op,
        "ran": raw[0] & 63,
        "frame_bits": 171,
        "frame_hex": raw.hex(),
    }
    if op in (4, 5, 0x0D, 0x0E):
        kind = msg[2] >> 5
        if kind not in (0, 1, 4):
            return None
        name = {
            4: "VCALL_ASSGN",
            5: "VCALL_ASSGN_DUP",
            0x0D: "DCALL_ASSGN_DUP",
            0x0E: "DCALL_ASSGN",
        }
        private = kind == 4
        row.update(
            type=name[op],
            grant=("voice-private" if private else "voice-group") if op in (4, 5) else "data",
            group=not private,
            call_type=kind,
            source=int.from_bytes(msg[3:5]),
            destination=int.from_bytes(msg[5:7]),
        )
        if channel_access >> 23:
            row.update(
                addressing="direct-frequency",
                bandwidth_code=msg[7] & 3,
                outbound_frequency_number=int.from_bytes(msg[8:10]),
                inbound_frequency_number=int.from_bytes(msg[10:12]),
                frequency_step_code=channel_access >> 21 & 3,
                frequency_base_code=channel_access >> 18 & 7,
            )
        else:
            row["channel"] = int.from_bytes(msg[7:9]) & 1023
    elif op == 0x17:
        flags, count = msg[1] >> 6, msg[1] & 63
        if not 0 < count <= len(msg) - 2:
            return None
        ident = msg[2 : 2 + count]
        row.update(type="DST_ID_INFO", segment=flags)
        if all(32 <= byte < 127 for byte in ident):
            row["station_part"] = ident.decode("ascii")
            if flags == 3:
                row["station_id"] = row["station_part"]
        else:
            row["station_hex"] = ident.hex()
    elif op == 0x18:
        ca = int.from_bytes(msg[11:14])
        row.update(type="SITE_INFO", location_id=int.from_bytes(msg[1:4]), channel_access=ca)
        if ca >> 23:
            row["addressing"] = "direct-frequency"
        else:
            pair = int.from_bytes(msg[15:18])
            row["channels"] = [pair >> 10 & 1023, pair & 1023]
    elif op == 0x19:
        row.update(
            type="SRV_INFO",
            location_id=int.from_bytes(msg[1:4]),
            service_information=int.from_bytes(msg[4:6]),
            restriction_information=int.from_bytes(msg[6:9]),
        )
    elif op == 0x1A:
        direct = channel_access >> 23
        mask = 0xFFFF if direct else 1023
        row.update(
            type="CCH_INFO",
            location_id=int.from_bytes(msg[1:4]),
            channels=[int.from_bytes(msg[i : i + 2]) & mask for i in (4, 6)],
        )
        if direct:
            row["addressing"] = "direct-frequency"
    elif op == 0x1B:
        direct = channel_access >> 23
        mask = 0xFFFF if direct else 1023
        row.update(
            type="ADJ_SITE_INFO",
            adjacent=[
                {"location_id": site, "channel": int.from_bytes(msg[i + 3 : i + 5]) & mask}
                for i in (1, 6, 11)
                if (site := int.from_bytes(msg[i : i + 3]))
            ],
        )
        if direct:
            row["addressing"] = "direct-frequency"
    elif op in (0x20, 0x22, 0x23, 0x24):
        name, action = {
            0x20: ("REG", "response"),
            0x22: ("REG_C", "clear"),
            0x23: ("REG_COMM", "command"),
            0x24: ("GRP_REG", "group"),
        }[op]
        i = 2 if op == 0x24 else 4
        radio_id = int.from_bytes(msg[i : i + 2])
        row.update(
            type=name,
            registration=action,
            radio=radio_id,
            parties=[{"scheme": "nxdn-radio", "role": "receiver", "value": str(radio_id)}],
        )
        if op in (0x20, 0x24):
            row["talkgroup"] = int.from_bytes(msg[i + 2 : i + 4])
            row["parties"].append(
                {"scheme": "nxdn-group", "role": "group", "value": str(row["talkgroup"])}
            )
        if op != 0x23:
            row["cause"] = msg[8 if op == 0x20 else 6]
    else:
        return None
    return row


def _scch(raw: bytes) -> dict | None:
    value = int.from_bytes(raw) >> 7
    index = value >> 23
    area = value >> 22 & 1
    a, b = value >> 17 & 31, value >> 12 & 31
    ident = value >> 1 & 2047
    individual = bool(value & 1)
    fields: dict = {
        "type": "scch",
        "variant": "idas",
        "info": 4 - index,
        "area": area,
        "frame_hex": raw.hex(),
        "frame_bits": 32,
        "repeater_1": a,
        "repeater_2": b,
    }
    if index == 3:
        if individual:
            return None
        fields.update(
            message="call-options",
            call_options=value >> 9 & 7,
            cipher_type=value >> 7 & 3,
            key_id=value >> 1 & 63,
        )
        if fields["cipher_type"] == 1:
            fields.update(protection="scrambled", encrypted=False, protected_voice=False)
        elif fields["cipher_type"]:
            fields.update(protection="encrypted", encrypted=True, protected_voice=True)
        else:
            fields["protected_voice"] = False
        if fields.get("encrypted"):
            fields["header_hex"] = fields.pop("frame_hex")
            fields["header_only"] = True
        return fields
    if index in (1, 2) and ident == 31:
        return None
    fields.update(identifier=ident, individual=individual)
    if not index and ident in (2041, 2044, 2045, 2046):
        fields["message"] = {2041: "site", 2044: "free", 2045: "halt", 2046: "idle"}[ident]
        if ident == 2041:
            fields.update(
                site_type=a,
                site_code=b,
                parties=[{"role": "site", "scheme": "idas-site", "value": str(b)}],
            )
        return fields
    fields["message"] = ("busy", "source", "target")[index]
    if index == 0 and a == 31:
        fields["message"] = "termination"
    elif index == 0 and a == 0 and individual:
        fields["message"] = "registration"
    group = not individual and index != 1
    fields["parties"] = [
        {
            "role": "sender" if index == 1 else "group" if group else "receiver",
            "scheme": "idas-group" if group else "idas-radio",
            "value": f"{b}-{ident}",
        }
    ]
    return fields


def _slow(segments, wave):
    """A seven-bit SCCH check needs a second checked word on the same frame grid."""
    previous = None
    sent = False
    fragments = []
    for hit, link, word, idas in segments:
        gap = (
            previous is None
            or abs(hit.at - previous[0].at - 192 * wave.sps) > wave.sps
            or (link ^ previous[1]) & 1
            or idas != previous[3]
        )
        if gap:
            sent = False
            fragments = []
        if idas:
            if not gap:
                for h, l, w in [(hit, link, word)] if sent else [previous[:3], (hit, link, word)]:
                    if fields := _scch(w):
                        fields.update(
                            lich=l,
                            outbound=bool(l & 1),
                            measurements=[
                                {"name": "symbol_rate", "value": wave.baud, "unit": "Bd"}
                            ],
                        )
                        yield (h.at + 18 * wave.sps) / wave.rate, fields
                sent = True
        else:
            sequence = word[0] >> 6
            if sequence == 3:
                fragments = []
            if sequence != 3 - len(fragments) or (
                fragments and (fragments[0][1][0] ^ word[0]) & 63
            ):
                fragments = []
            else:
                fragments.append((hit, word))
                if len(fragments) == 4:
                    message = 0
                    for _, part in fragments:
                        message = message << 18 | int.from_bytes(part[1:]) >> 6
                    if message >> 64 & 63 in (1, 0x08, 0x10, 0x30, 0x31, 0x32, 0x33) and (
                        fields := _fields(message.to_bytes(9))
                    ):
                        fields.update(
                            variant="sacch",
                            ran=word[0] & 63,
                            lich=link,
                            outbound=bool(link & 1),
                            frame_bits=128,
                            measurements=[
                                {"name": "symbol_rate", "value": wave.baud, "unit": "Bd"}
                            ],
                        )
                        if not fields.get("encrypted"):
                            fields["frame_hex"] = b"".join(p for _, p in fragments).hex()
                        yield (fragments[0][0].at + 18 * wave.sps) / wave.rate, fields
                    fragments = []
        previous = hit, link, word, idas


def _packets(blocks, wave):
    """Accept only a complete countdown on one channel with a valid packet CRC."""
    header = None
    chunks = []
    for sample, link, raw, fields in blocks:
        if fields:
            header = fields if fields["opcode"] in (9, 0x38) and not fields["encrypted"] else None
            first = sample
            chunks = []
            continue
        if header is None:
            continue
        large = len(raw) == 25
        msg = raw[1:23] if large else raw[:10]
        remaining = header["blocks"] - len(chunks)
        if (
            header["lich"] != link
            or (header["variant"] == "facch2") != large
            or (large and header["ran"] != raw[0] & 63)
            or msg[0] & 63 != (11 if header["opcode"] == 9 else 0x39)
            or msg[1] != remaining * 17
            or sample - first > (len(chunks) + 1) * 193 * wave.sps
        ):
            header = None
            continue
        chunks.append(raw)
        if remaining:
            continue
        body = b"".join(b[3:23] if large else b[2:10] for b in chunks)
        length = len(body) - header["padding"]
        if length >= 4 and header["padding"] < len(msg) - 2:
            crc = 0xFFFFFFFF
            for octet in body[:length]:
                crc ^= octet << 24
                for _ in range(8):
                    crc = ((crc << 1) & 0xFFFFFFFF) ^ (0x04C11DB7 if crc >> 31 else 0)
            if crc == 0:
                payload = body[: length - 4]
                packet = dict(
                    header,
                    type="data-packet",
                    data_hex=payload.hex(),
                    frame_hex=header["frame_hex"] + b"".join(chunks).hex(),
                    frame_bits=header["frame_bits"] * (len(chunks) + 1),
                )
                # DSD-FME nxdn_dcall_data identifies the 83 00 application as
                # text. Keep newlines and Latin-1, and look for the checked GPS
                # record in clear short-data calls.
                if header["opcode"] == 0x38:
                    if payload.startswith(b"\x83\0"):
                        text = payload[2:].rstrip(b"\0")
                        if text and all(
                            octet in (9, 10, 13) or 32 <= octet < 127 or octet >= 160
                            for octet in text
                        ):
                            encoding = "latin-1" if any(octet >= 128 for octet in text) else "ascii"
                            packet.update(text=text.decode(encoding), encoding=encoding)
                    from airsweeper import listen_dmr_data

                    for offset in range(max(0, len(payload) - 39)):
                        if fix := listen_dmr_data.gps_text(payload[offset : offset + 40]):
                            fix.pop("position_format", None)
                            packet.update(fix)
                            break
                yield first / wave.rate, packet
        header = None


def _raw_bits(soft: np.ndarray) -> bytes:
    """Recover the candidate frame bytes from soft bits without accepting the CRC."""
    length = len(soft)
    if length == 60:
        columns, pattern = 12, [1, 1, 1, 1, 1, 0]
    elif length == 144:
        columns, pattern = 16, [1, 0, 1, 1]
    else:
        columns, pattern = 12, [1, 1, 1, 0, 1, 1, 1, 1, 1, 1, 1, 0, 1, 1]
    ordered = soft.reshape(columns, -1).T.reshape(length)
    keep = np.tile(np.array(pattern, bool), length // sum(pattern))
    full = np.zeros(len(keep))
    full[keep] = ordered
    bits = radio.viterbi(full.reshape(1, -1, 2), radio.K5, 4)[0, :-4]
    return np.packbits(bits).tobytes()


def frames(
    bank: radio.Bank,
    *,
    site_history: SiteHistory | None = None,
    base_sample: int = 0,
    owned: range | None = None,
    partials: bool = False,
) -> Iterator[tuple[float, dict]]:
    """Read checked frames; only owned CACs can advance replay's site history."""
    access: SiteHistory = {} if site_history is None else site_history
    for wave in (radio.NARROW, radio.NXDN_WIDE):
        symbols = bank.symbols(wave)
        candidates = []
        for hit in symbols.hits(radio.levels_of(radio.NXDN_SYNC), 0.92):
            levels = symbols.read(hit, 10, 182)
            if levels is None or not bank.on_channel(hit, 2000):
                continue
            levels = levels * radio.nxdn_mask()
            if min(abs(levels[:8])) < 1.6:
                continue
            bits = (levels[:8] < 0).astype(np.int64)
            if bits[:4].sum() % 2 != bits[7]:
                continue
            link = int(radio.number(bits[:7]))
            soft = radio.soft_bits(levels[8:])
            idas = link in (
                0x60,
                0x61,
                0x62,
                0x63,
                0x68,
                0x69,
                0x6E,
                0x6F,
                0x70,
                0x71,
                0x72,
                0x73,
                0x75,
                0x76,
                0x77,
            )
            candidates.append((hit, link, idas, soft))
        if not candidates:
            continue

        control = [row for row in candidates if row[1] in (1, 5)]
        if control:
            words = radio.nxdn_data(np.stack([row[3][:300] for row in control]))
            # Bind the addressing mode to a recent SITE_INFO on this RAN,
            # polarity and carrier. A logical SITE_INFO explicitly resets it.
            for (hit, link, _, soft_row), word in zip(control, words, strict=True):
                if word is None:
                    if not partials:
                        continue
                    # Keep a clear, parsed CAC body from a failed check as an isolated partial.
                    raw = _raw_bits(soft_row[:300])
                    fields = _cac(raw)
                    if (
                        fields is not None
                        and not fields.get("protected")
                        and not fields.get("encrypted")
                    ):
                        fields.pop("parties", None)
                        fields.update(bytes=list(raw), bytes_hex=raw.hex())
                        delay = (hit.at + 18 * wave.sps) / wave.rate
                        yield (
                            delay,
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
                delay = (hit.at + 18 * wave.sps) / wave.rate
                sample = base_sample + round(bank.rate * delay)
                if owned is not None and sample not in owned:
                    continue
                # Each bank can centre itself differently. Compare the offsets
                # from the channel's original centre, not the residuals.
                centre = bank.centre + hit.centre
                key = wave.baud, word[0] & 63, hit.inner > 0
                entry = access.get(key)
                if entry is None:
                    last, carrier, ca = sample, centre, 0
                    state: dict = {"parts": [], "started": False, "carrier": centre}
                else:
                    last, carrier, ca = entry[:3]
                    if len(entry) > 3 and isinstance(entry[3], dict):
                        state = entry[3]
                    else:
                        state = {"parts": [], "started": False, "carrier": centre}
                    if abs(float(state.get("carrier", centre)) - centre) > 600:
                        state["parts"] = []
                        state["started"] = False
                    state["carrier"] = centre
                stale = sample - last > SITE_INFO_TTL_S * bank.rate or abs(carrier - centre) > 600
                if fields := _cac(word, channel_access=ca):
                    if fields["type"] == "SITE_INFO":
                        state = {
                            "parts": [],
                            "started": False,
                            "carrier": centre,
                        }
                        access[key] = sample, centre, fields["channel_access"], state
                    elif fields["type"] == "DST_ID_INFO":
                        flags = fields.pop("segment")
                        parts: list[str] = state.setdefault("parts", [])
                        started = bool(state.get("started", False))
                        part = fields.get("station_part")
                        if part is None:
                            # Keep the non-printable bytes in station_hex, but never
                            # join a printable prefix and suffix across the gap.
                            parts = []
                            started = False
                        else:
                            if flags & 2:
                                parts = []
                                started = True
                            if started:
                                parts.append(part)
                            if flags & 1:
                                if started and parts:
                                    fields["station_id"] = "".join(parts)
                                parts = []
                                started = False
                        state["parts"] = parts
                        state["started"] = started
                        access[key] = last, carrier, ca, state
                    # A stale advertisement does not authorise interpreting a
                    # new assignment.
                    if ca >> 23 and stale and "grant" in fields:
                        continue
                    fields.update(
                        lich=link,
                        outbound=True,
                        rf_channel=0,
                        measurements=[{"name": "symbol_rate", "value": wave.baud, "unit": "Bd"}],
                    )
                    yield delay, fields
            candidates = [row for row in candidates if row[1] not in (1, 5)]
            if not candidates:
                continue

        # Extra carriers must not multiply the number of trellis walks per sync.
        soft = np.stack([row[3] for row in candidates])
        whole = radio.nxdn_data(soft)
        halves = radio.nxdn_data(soft[:, 60:].reshape(-1, 144))
        segments = []
        blocks = []
        for is_idas in (False, True):
            indices = [
                i
                for i, (_, link, idas, _) in enumerate(candidates)
                if idas == is_idas and (idas or 0x30 <= link <= 0x37 or 0x50 <= link <= 0x57)
            ]
            words = radio.nxdn_data(soft[indices, :60], idas=is_idas)
            for i, word in zip(indices, words, strict=True):
                if word is not None:
                    hit, link, _, _ = candidates[i]
                    segments.append((hit, link, word, is_idas))
        segments.sort(key=lambda item: item[0].at)
        for i, (hit, link, _, _) in enumerate(candidates):
            for offset, raw in ((0, whole[i]), (60, halves[2 * i]), (204, halves[2 * i + 1])):
                if raw is None:
                    if not partials:
                        continue
                    if wave.baud >= 4800:
                        if offset:
                            continue
                        soft_bits = soft[i]
                    else:
                        if offset == 0:
                            continue
                        start_bit = 60 if offset == 60 else 204
                        soft_bits = soft[i][start_bit : start_bit + 144]
                    raw = _raw_bits(soft_bits)
                    fields = _fields(raw)
                    if (
                        fields is not None
                        and not fields.get("protected")
                        and not fields.get("encrypted")
                    ):
                        fields.pop("parties", None)
                        fields.update(
                            bytes=list(raw),
                            bytes_hex=raw.hex(),
                            lich=link,
                            rf_channel=link >> 5,
                            function=link >> 3 & 3,
                            option_bits=link >> 1 & 3,
                            outbound=bool(link & 1),
                        )
                        sample = hit.at + (18 + offset // 2) * wave.sps
                        yield (
                            sample / wave.rate,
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
                sample = hit.at + (18 + offset // 2) * wave.sps
                fields = _fields(raw)
                blocks.append((sample, link, raw, fields))
                if fields is None:
                    continue
                fields.update(
                    lich=link,
                    rf_channel=link >> 5,
                    function=link >> 3 & 3,
                    option_bits=link >> 1 & 3,
                    outbound=bool(link & 1),
                    measurements=[{"name": "symbol_rate", "value": wave.baud, "unit": "Bd"}],
                )
                yield sample / wave.rate, fields
        yield from _packets(blocks, wave)
        yield from _slow(segments, wave)

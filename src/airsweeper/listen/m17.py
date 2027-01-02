"""M17 specification 2.2, link setup, stream LICH and packet mode, including appendix E."""

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, timedelta

import numpy as np

from airsweeper.detectors import fourfsk as radio
from airsweeper.detectors import hdlc
from airsweeper.listen import Batch
from airsweeper.listen.bank import IQ, RATE
from airsweeper.listen.positions import _m17
from airsweeper.listen.recordings import Cut
from airsweeper.listen.sync import receive
from airsweeper.listen_aprs import report as aprs_report

VERSION = 4


def _callsign(address: bytes) -> str:
    value = int.from_bytes(address)
    if value == 0xFFFFFFFFFFFF:
        return "@ALL"
    if value >= 40**9:
        return ""
    text = ""
    while value:
        value, digit = divmod(value, 40)
        text += " ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-/."[digit]
    return text


def _info(raw: bytes) -> dict:
    kind = int.from_bytes(raw[12:14])
    fields: dict = {
        "type": "link-setup",
        "frame_hex": raw.hex(),
        "stream": bool(kind & 1),
        "data_type": kind >> 1 & 3,
        "encryption_type": kind >> 3 & 3,
        "subtype": kind >> 5 & 3,
        "can": kind >> 7 & 15,
        "signed": bool(kind & 2048),
        "reserved": kind >> 12,
        "meta_hex": raw[14:28].hex(),
        "parties": [],
    }
    if fields["encryption_type"] == 1:
        fields.update(protection="scrambled", encrypted=False)
    elif fields["encryption_type"] >= 2:
        fields.update(protection="encrypted", encrypted=True)
    for label, addr in (("destination", raw[:6]), ("source", raw[6:12])):
        fields[label + "_hex"] = addr.hex()
        if name := _callsign(addr):
            fields[label] = name
            fields["parties"].append({"scheme": "callsign", "role": label, "value": name})
    if fix := _m17(raw):
        fields.update(latitude=fix.latitude, longitude=fix.longitude)
        fields.update(
            (key, value)
            for key, value in (
                ("altitude_m", fix.altitude_m),
                ("speed_kmh", fix.speed_kmh),
                ("course_deg", fix.course_deg),
            )
            if value is not None
        )
    elif not fields["encryption_type"] and fields["subtype"] == 2 and raw[26:28] == b"\0\0":
        # M17 Extended Callsign META (type 2, not GNSS type 1). A repeater's
        # originator is distinct from the station in this frame's source field.
        originator = _callsign(raw[14:20])
        reflector = _callsign(raw[20:26])
        if originator not in ("", "@ALL"):
            fields["originator"] = originator
            fields["parties"].append(
                {"scheme": "callsign", "role": "originator", "value": originator}
            )
            if reflector not in ("", "@ALL"):
                fields["reflector"] = reflector
                fields["parties"].append(
                    {"scheme": "callsign", "role": "reflector", "value": reflector}
                )
    return fields


def _decode(levels: np.ndarray, setup: bool) -> np.ndarray:
    order, mask = radio._m17_order()
    soft = (radio.soft_bits(levels) * (1 - 2 * mask))[order]
    keep = np.resize(
        np.array([1, *[1, 0, 1, 1] * 15] if setup else [1] * 7 + [0], bool), 488 if setup else 420
    )
    values = np.zeros(keep.size)
    values[keep] = soft
    return radio.viterbi(values.reshape(1, -1, 2), radio.K5, 4)[0, :-4]


def _packet(symbols: radio.Symbols, hit: radio.Hit) -> dict | None:
    parts = bytearray()
    for n in range(33):
        levels = symbols.read(hit, (n + 1) * 192, 192)
        if (
            levels is None
            or np.count_nonzero(np.sign(levels[:8]) != np.sign(radio.levels_of("75FF"))) > 1
        ):
            return None
        bits = _decode(levels[8:], False)
        count = int(radio.number(bits[201:206]))
        chunk = np.packbits(bits[:200]).tobytes()
        if not bits[200]:
            if count != n:
                return None
            parts.extend(chunk)
            continue
        if not 1 <= count <= 25:
            return None
        parts.extend(chunk[:count])
        if len(parts) < 3 or radio.crc16(
            np.unpackbits(np.frombuffer(parts, np.uint8)), 0x5935, 0xFFFF
        ):
            return None
        fields: dict = {
            "type": "packet",
            "frame_hex": parts.hex(),
            "packet_frames": n + 1,
            "last_bytes": count,
            "protocol_id": parts[0],
            "payload_hex": parts[1:-2].hex(),
        }
        payload = bytes(parts[1:-2])
        if parts[0] == 5 and parts[-3] == 0:
            with contextlib.suppress(UnicodeDecodeError):
                fields["text"] = parts[1:-3].decode("utf-8")
        elif parts[0] == 1:
            frame = payload[:-2] if hdlc.check_passes(payload) else payload
            packet = hdlc.parse_ax25(frame)
            if packet:
                source, destination, *path = packet.path.split(">")
                fields.update(
                    protocol="ax25",
                    ax25_hex=frame.hex(),
                    source=source,
                    destination=destination,
                    path=path,
                    control=packet.control,
                    pid=packet.pid,
                    info_hex=packet.info.hex(),
                    parties=[
                        {"scheme": "callsign", "role": "sender", "value": source},
                        {"scheme": "callsign", "role": "receiver", "value": destination},
                        *(
                            {"scheme": "callsign", "role": "relay", "value": relay}
                            for relay in path
                        ),
                    ],
                )
                if packet.aprs and (report := aprs_report(packet.info, destination)) is not None:
                    fields["report"] = report
                    if "text" in report:
                        fields["text"] = report["text"]
                    if receiver := report.get("receiver"):
                        recipient = {
                            "scheme": "callsign",
                            "role": "receiver",
                            "value": receiver,
                        }
                        if recipient not in fields["parties"]:
                            fields["parties"].append(recipient)
                    for key in (
                        "latitude",
                        "longitude",
                        "altitude_m",
                        "speed_kmh",
                        "course_deg",
                        "measurements",
                    ):
                        if key in report:
                            fields[key] = report[key]
        return fields
    return None


def _lich(levels: np.ndarray) -> tuple[int, bytes] | None:
    """The four Golay words carry five setup bytes and the chunk number."""
    order, mask = radio._m17_order()
    bits = (radio.bits_of_levels(levels) ^ mask)[order[:96]]
    value = 0
    for received in radio.number(bits.reshape(4, 24)):
        word, errors = radio.golay_24_12().nearest(int(received))
        if errors > 3:
            return None
        value = value << 12 | word
    index = (value >> 5) & 7
    if index >= 6 or value & 31:
        return None
    return index, (value >> 8).to_bytes(5)


@dataclass
class _Stream:
    """A sliding cycle of six consecutive chunks, kept across receive windows."""

    last_sample: int = 0
    reported: bytes | None = None
    previous: int = -1
    chunks: dict[int, tuple[int, bytes]] = field(default_factory=dict)

    def add(self, sample: int, index: int, data: bytes) -> tuple[int, dict] | None:
        symbol = RATE // radio.M17.baud
        period = 192 * symbol
        gap = sample - self.last_sample
        if abs(gap - period) > symbol or index != (self.previous + 1) % 6:
            self.chunks.clear()
        # Do not repeat the initial setup or report it again every 240 ms.
        if gap > 6 * period:
            self.reported = None
        self.previous, self.last_sample = index, sample
        self.chunks[index] = sample, data
        if len(self.chunks) < 6:
            return None
        raw = b"".join(self.chunks[i][1] for i in range(6))
        if raw == self.reported or not raw[13] & 1:
            return None
        if radio.crc16(np.unpackbits(np.frombuffer(raw, np.uint8)), 0x5935, 0xFFFF):
            return None
        self.reported = raw
        first = self.chunks[(index + 1) % 6][0]
        return first, _info(raw)


def frames(iq: IQ) -> Iterator[tuple[int, dict]]:
    wave = radio.M17
    stream = _Stream()
    for start in range(0, len(iq), 3 * RATE):
        base = max(0, start - RATE // 10)
        part = iq[base : start + 3 * RATE + 3 * RATE // 2]
        if len(part) < RATE // 25:
            continue
        bank = receive(part)
        symbols = bank.symbols(wave)
        for hit in symbols.hits(radio.levels_of("55F7"), 0.95):
            sample = base + round(hit.at * RATE / wave.rate)
            if not start <= sample < start + 3 * RATE or not bank.on_channel(hit, 2500):
                continue
            levels = symbols.read(hit, 8, 184)
            if levels is None:
                continue
            # hits accepts either polarity. FF5D is 55F7 upside down, so
            # undo that inversion before reading the stream's LICH.
            if (chunk := _lich(-levels)) and (late := stream.add(sample, *chunk)):
                yield late
            bits = _decode(levels, True)
            if radio.crc16(bits, 0x5935, 0xFFFF):
                continue
            # A short sync and CRC alone admit chance matches. Check the convolutional code too.
            padded = np.pad(bits, (4, 4))
            a = padded[4:] ^ padded[1:-3] ^ padded[:-4]
            b = padded[4:] ^ padded[3:-1] ^ padded[2:-2] ^ padded[:-4]
            sent = np.column_stack((a, b)).ravel()[
                np.resize(np.array([1, *[1, 0, 1, 1] * 15], bool), 488)
            ]
            order, mask = radio._m17_order()
            if np.count_nonzero(sent != (radio.bits_of_levels(levels) ^ mask)[order]) > 20:
                continue
            raw = np.packbits(bits).tobytes()
            stream = _Stream(sample, raw)
            fields = _info(raw)
            yield sample, fields
            if (
                not fields["stream"]
                and not fields["encryption_type"]
                and (packet := _packet(symbols, hit))
            ):
                parties = list(fields["parties"])
                seen = {
                    (party.get("scheme"), party.get("role"), party.get("value"))
                    for party in parties
                }
                for party in packet.get("parties", []):
                    key = (party.get("scheme"), party.get("role"), party.get("value"))
                    if key not in seen:
                        parties.append(party)
                        seen.add(key)
                yield sample + 1920, {**packet, "parties": parties, "can": fields["can"]}


def read(iq: IQ, cut: Cut, hz: int) -> Batch:
    batch = Batch()
    for sample, fields in frames(iq):
        row = {
            "utc": (cut.start.astimezone(UTC) + timedelta(seconds=sample / RATE)).isoformat(),
            "frequency_hz": hz,
            "sample_offset": cut.first + round(sample * cut.rate / RATE),
            "decoder": "m17",
            "decoder_version": str(VERSION),
        }
        if "latitude" in fields:
            position = {
                key: fields[key]
                for key in ("latitude", "longitude", "altitude_m", "speed_kmh", "course_deg")
                if key in fields
            }
            batch.positions.append(
                dict(row, format="m17", check="LSF CRC16", passed=True, **position)
            )
        batch.messages.append(
            dict(
                row,
                mode="m17",
                check="LSF and packet CRC16" if fields["type"] == "packet" else "LSF CRC16",
                passed=True,
                decoded=fields,
            )
        )
    return batch

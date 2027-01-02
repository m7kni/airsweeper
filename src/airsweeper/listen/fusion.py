"""Yaesu Amateur Radio Digital Specifications 1.02, tables 4-1 to 4-5 and section 4.5."""

from collections.abc import Iterator
from datetime import UTC, timedelta

import numpy as np

from airsweeper.detectors import fourfsk as radio
from airsweeper.listen import Batch
from airsweeper.listen.bank import IQ, RATE
from airsweeper.listen.positions import _ysf
from airsweeper.listen.recordings import Cut
from airsweeper.listen.sync import receive
from airsweeper.listen_aprs import _mic_e_altitude

VERSION = 4

PN = bytes.fromhex("93d751219c2f6cd0ef0ff83df1732094ed1e7cd8")
KINDS = ("header", "communication", "terminator", "test")
MODES = ("vd1", "data-fr", "vd2", "voice-fr")


def _decode(levels: np.ndarray, *, fich: bool = False) -> bytes | None:
    # Both DCH sizes and FICH use twenty rows of dibits, read by columns.
    pairs = radio.soft_bits(levels).reshape(-1, 20, 2).transpose(1, 0, 2)
    bits = radio.viterbi(pairs.reshape(1, -1, 2), radio.K5, 4)[0, :-4]
    if fich:
        words = [radio.golay_24_12().nearest(int(n)) for n in radio.number(bits.reshape(4, 24))]
        if any(distance > 3 for _, distance in words):
            return None
        bits = np.array([word >> i & 1 for word, _ in words for i in range(11, -1, -1)])
    raw = np.packbits(bits).tobytes()
    if radio.crc16(bits[:-16]) ^ 0xFFFF != int.from_bytes(raw[-2:]):
        return None
    return raw


def _names(fields: dict, index: int, payload: bytes) -> None:
    if fields["cs"] != 2:
        return
    for offset in range(0, len(payload), 10):
        slot = index + offset // 10
        chunk = payload[offset : offset + 10]
        if slot > 5 or not all(32 <= byte <= 126 for byte in chunk):
            continue
        if slot == 0 and fields["cm"] == 1:
            labels = ("destination_id", "source_id")
        elif slot >= 4:
            labels = ("downlink_id", "uplink_id") if slot == 4 else ("relay_id", "radio_id")
        else:
            labels = (("destination", "source", "downlink", "uplink")[slot],)
        width = 10 // len(labels)
        for i, label in enumerate(labels):
            value = chunk[i * width : (i + 1) * width].decode("ascii").strip()
            if value:
                fields[label] = value
                scheme = "ysf-radio" if label.endswith("_id") else "callsign"
                if label == "destination" and fields["cm"] == 0:
                    scheme = "ysf-group"
                fields["parties"].append({"scheme": scheme, "role": label, "value": value})


def _frame(header: bytes, levels: np.ndarray | None) -> dict:
    a, b, c, d = header[:4]
    fi, dt, fn = a >> 6, c & 3, (b >> 3) & 7
    fields: dict = {
        "type": KINDS[fi],
        "variant": MODES[dt],
        "fi": fi,
        "cs": a >> 4 & 3,
        "cm": a >> 2 & 3,
        "bn": a & 3,
        "bt": b >> 6,
        "fn": fn,
        "ft": b & 7,
        "reserved": c >> 7,
        "dev": c >> 6 & 1,
        "mr": c >> 3 & 7,
        "voip": c >> 2 & 1,
        "dt": dt,
        "sql": d >> 7,
        "sc": d & 127,
        "parties": [],
        "fich_hex": header.hex(),
        "frame_hex": header.hex(),
    }
    if levels is None or fi == 3 or (fi == 1 and dt == 3 and (fn, b & 7) != (0, 1)):
        return fields
    blocks = levels.reshape(5, 72)
    if fi == 1 and dt == 3:
        channels = (levels[:180],)
    elif fi != 1 or dt == 1:
        channels = (blocks[:, :36], blocks[:, 36:])
    else:
        channels = (blocks[:, : 20 if dt == 2 else 36],)
    for i, channel in enumerate(channels):
        raw = _decode(channel.ravel())
        if raw is None:
            continue
        payload = bytes(x ^ y for x, y in zip(raw[:-2], PN[: len(raw) - 2], strict=True))
        fields["frame_hex"] += raw.hex()
        fields[f"dch{i + 1}_hex"] = payload.hex()
        if fi != 1:
            index = 2 * i
        elif dt == 3:
            index = 4
        elif dt == 1:
            index = 4 * fn + 2 * i
        else:
            index = fn if dt == 2 else 2 * fn
        _names(fields, index, payload)
    return fields


class _Data:
    """Collect checked Data FR channels in frame order (table 4-5)."""

    def __init__(self):
        self.parts = bytearray()
        self.control = b""
        self.previous = None
        self.names = []

    def accept(self, fields: dict, adjacent: bool) -> None:
        bn, bt, fn, ft = (fields[k] for k in ("bn", "bt", "fn", "ft"))
        previous, self.previous = self.previous, None
        if (
            fields["fi"] != 1
            or fields["dt"] != 1
            or fields["cs"] != 2
            or bn > bt
            or fn > ft
            or ft < 1
            or (bn < bt and ft != 7)
            or "dch1_hex" not in fields
            or "dch2_hex" not in fields
        ):
            return
        first = bytes.fromhex(fields["dch1_hex"])
        second = bytes.fromhex(fields["dch2_hex"])
        if not bn and not fn:
            self.parts.clear()
            self.names = fields["parties"].copy()
            self.control = first + second
        else:
            if (
                not adjacent
                or previous is None
                or any(
                    fields[k] != previous[k] for k in ("cm", "sc", "sql", "bt", "voip", "dev", "mr")
                )
            ):
                return
            if fn == 0:
                if (
                    previous["fn"] != 7
                    or previous["bn"] + 1 != bn
                    or self.control != first + second
                ):
                    return
            else:
                if previous["bn"] != bn or previous["ft"] != ft or previous["fn"] + 1 != fn:
                    return
                if fn == 1:
                    if bn == 0:
                        self.names.extend(fields["parties"])
                    self.parts.extend(second)
                else:
                    self.parts.extend(first + second)
        self.previous = fields
        if fn == ft and bn == bt:
            # The last DT field can include padding. Its length is application specific.
            fields.update(data_hex=self.parts.hex(), blocks=bt + 1, parties=self.names.copy())
            text = bytes(self.parts).rstrip(b"\0 ")
            if text and all(
                byte in (9, 10, 13) or 32 <= byte < 127 or byte >= 160 for byte in text
            ):
                fields["text"] = text.decode("latin-1")
                fields["encoding"] = "latin-1" if any(b >= 128 for b in text) else "ascii"
            self.previous = None


def frames(iq: IQ) -> Iterator[tuple[int, dict]]:
    """One result per sync, requiring both channel checks or a second FICH on the grid."""
    wave = radio._RRC_4800
    last = None
    data = _Data()
    parts = b""
    for start in range(0, len(iq), 4 * RATE):
        base = max(0, start - RATE // 4)
        part = iq[base : start + 4 * RATE + RATE // 4]
        if len(part) < RATE // 40:
            continue
        bank = receive(part)
        symbols = bank.symbols(wave)
        for hit in symbols.hits(radio.levels_of(radio.YSF_SYNC), 0.82):
            sample = base + round(hit.at * RATE / wave.rate)
            if not start <= sample < start + 4 * RATE or not bank.on_channel(hit, 2500):
                continue
            info = symbols.read(hit, 20, 100)
            if info is None or (header := _decode(info, fich=True)) is None:
                continue
            fields = _frame(header, symbols.read(hit, 120, 360))
            checked = len(fields["frame_hex"]) > 12
            adjacent = last is not None and abs(sample - last[0] - 4800) < 96
            if last is not None and (last[2] or adjacent):
                yield last[0], last[1]
            data.accept(fields, adjacent)
            dt, fn = fields["dt"], fields["fn"]
            first = 6 if dt == 2 else 3
            if (
                fields["fi"] == 1
                and dt in (0, 2)
                and "dch1_hex" in fields
                and first <= fn <= fields["ft"]
            ):
                if fn == first:
                    parts = bytes.fromhex(fields["dch1_hex"])
                elif (
                    parts
                    and adjacent
                    and last is not None
                    and last[1]["fn"] + 1 == fn
                    and all(
                        fields[k] == last[1][k] for k in ("dt", "ft", "cm", "bn", "bt", "sc", "cs")
                    )
                ):
                    parts += bytes.fromhex(fields["dch1_hex"])
                else:
                    parts = b""
                if fn == fields["ft"] and parts:
                    fields["data_hex"] = parts.hex()
                if fn == fields["ft"] and (fix := _ysf(parts)):
                    fields.update(
                        latitude=fix.latitude, longitude=fix.longitude, gps_hex=parts.hex()
                    )
                    if fix.speed_kmh is not None:
                        fields.update(speed_kmh=fix.speed_kmh, certainty="decoded")
                    if fix.course_deg is not None:
                        fields["course_deg"] = fix.course_deg
                    altitude = _mic_e_altitude(parts[17:].decode("latin-1", "replace"))
                    if altitude is not None:
                        fields["altitude_m"] = altitude
            else:
                parts = b""
            last = sample, fields, checked or adjacent
    if last is not None and last[2]:
        yield last[0], last[1]


_SOURCE = ("source", "source_id", "radio_id")


def _continues(sample: int, fields: dict, previous: tuple[int, dict] | None) -> bool:
    if previous is None or fields["fi"] != 1:
        return False
    at, before = previous
    if abs(sample - at - 4800) >= 96 or any(
        fields[k] != before[k]
        for k in ("dt", "cs", "cm", "bn", "bt", "sql", "sc", "voip", "dev", "mr")
    ):
        return False
    if before["fi"] == 0:
        return fields["fn"] == 0
    return (
        before["fi"] == 1
        and fields["ft"] == before["ft"]
        and fields["fn"] == (before["fn"] + 1) % (before["ft"] + 1)
    )


def read(iq: IQ, cut: Cut, hz: int) -> Batch:
    batch = Batch()
    start_utc = cut.start.astimezone(UTC)
    previous = None
    header, names = {}, {}
    for sample, fields in frames(iq):
        if not _continues(sample, fields, previous):
            header, names = {}, {}
        here = {key: fields[key] for key in _SOURCE if key in fields}
        if fields["fi"] == 0:
            header = here
        elif fields["fi"] == 1:
            if fields["fn"] == 0:
                names = {}
            # Only checked DCH identity fields are present in `here`. A new
            # source in the superframe must not leave an old header in use.
            if any(header[key] != here[key] for key in header.keys() & here.keys()):
                header = {}
            names.update(here)
        previous = sample, fields
        row = {
            "utc": (start_utc + timedelta(seconds=sample / RATE)).isoformat(),
            "frequency_hz": hz,
            "sample_offset": cut.first + round(sample * cut.rate / RATE),
            "decoder": "ysf",
            "decoder_version": str(VERSION),
        }
        if "latitude" in fields:
            motion = {
                key: fields[key]
                for key in ("altitude_m", "speed_kmh", "course_deg", "certainty")
                if key in fields
            }
            batch.positions.append(
                dict(
                    row,
                    format="ysf",
                    latitude=fields["latitude"],
                    longitude=fields["longitude"],
                    **motion,
                    **(header | names),
                )
            )
        check = "FICH Golay and CRC16"
        if len(fields["frame_hex"]) > 12:
            check += " and DCH CRC16"
        batch.messages.append(dict(row, mode="ysf", check=check, passed=True, decoded=fields))
    return batch

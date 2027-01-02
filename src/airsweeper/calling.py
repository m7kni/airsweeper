"""Clear MDC1200 and FleetSync signalling on narrow FM.

Public protocol references:
- MDC1200 framing and double-packet address roles (`0x35`, argument `0x89`,
  Call Alert `0x810D`/`0x830D`, Voice Selective Call `0x8015`/`0x8205`/`0x8215`):
  AllStarLink/app_rpt (`apps/app_rpt/rpt_mdc1200.c`) and
  gatekeep/RepeaterController (`Opcodes.cs`).
- FleetSync multi-block framing, extended fleet (`raw[1] & 1`), status
  (`raw[1] & 0x40`, `raw[0] >> 1`), and extended text/data (`(raw[1] & 0xFE) == 0x42`):
  `russinnes/fsync-mdc1200-decode` (`fsync_decode.c`),
  DSheirer/sdrtrunk (`Fleetsync2Message.java`, `Status.java`, `CRCFleetsync.java`),
  and Newspicel/sdrmm (`frame.rs`).
- FleetSync GPS (`subcmd 0xF4` / `raw[1] & 0x02`) position coordinates are not
  decoded because public sources do not settle the hemisphere bits or
  non-overlapping longitude fractional minutes.

Both use 1200 and 1800 Hz at 1200 Bd. Only return complete, checked frames.
Do not repair errors or infer payloads.
"""

import numpy as np
from scipy import signal

from airsweeper.detectors.aviation import _reflected_crc
from airsweeper.detectors.trunking import _mpt_passes

AUDIO = 12000
_SPS = AUDIO // 1200
_MDC = np.unpackbits(np.frombuffer(bytes.fromhex("07 09 2a 44 6f"), np.uint8))
# A 1200 Hz symbol holds the previous bit, 1800 Hz changes it. The first
# symbol depends on the last preamble bit, so look for 39 known transitions.
_HOLD = (_MDC[1:] == _MDC[:-1]).astype(np.uint8).tobytes()
_FLEET = np.unpackbits(np.frombuffer(bytes.fromhex("aa aa 23 eb"), np.uint8)).tobytes()


_MDC_DOUBLE = {0x35, 0x55}
_MDC_DOUBLE_COMMANDS = {
    (0x81, 0x0D): "call alert",
    (0x83, 0x0D): "call alert",
    (0x80, 0x15): "selective call",
    (0x82, 0x05): "selective call",
    (0x82, 0x15): "selective call",
}
_FLEET_MAX_PAYLOAD = 128
# A sync plus 24 blocks (two headers and up to 22 data blocks) takes 1.31 s.
LOOKAHEAD = 1.5


def _mdc_block(bits):
    # Undo the 7 by 16 interleaver. The 56 systematic bits precede their
    # convolutional checks, even on the second block of a double packet.
    bits = bits.reshape(7, 16).T.ravel()
    info = bits[:56]
    padded = np.pad(info, (6, 0))
    if not np.array_equal(bits[56:], info ^ padded[4:-2] ^ padded[1:-5] ^ padded[:-6]):
        return None
    data = np.packbits(info, bitorder="little").tobytes()
    if _reflected_crc(data[:4], 0) ^ 65535 != int.from_bytes(data[4:6], "little"):
        return None
    return data


def _mdc(symbols):
    # The sync word ends in one. Differential coding runs across both
    # blocks, so do not restart from one at the second block.
    bits = 1 ^ np.bitwise_xor.accumulate(1 - symbols[:224])
    data = _mdc_block(bits[:112])
    if data is None:
        return None
    count = 112
    extra = b""
    unit = int.from_bytes(data[2:4])
    fields: dict[str, object] = {
        "type": "unit signalling",
        "opcode": data[0],
        "argument": data[1],
        "unit": unit,
    }
    if data[0] in _MDC_DOUBLE:
        if len(bits) < 224 or (extra := _mdc_block(bits[112:224])) is None:
            return None
        count = 224
        addressed = data[0] == 0x35 and data[1] == 0x89
        # RepeaterController names this as rekeying, not clear call signalling.
        if addressed and extra[0] == 0x86:
            return None
        second_unit = int.from_bytes(extra[2:4])
        fields.update(
            second_opcode=extra[0],
            second_argument=extra[1],
            second_unit=second_unit,
        )
        if addressed and (command := _MDC_DOUBLE_COMMANDS.get((extra[0], extra[1]))):
            fields.update(
                command=command,
                source=second_unit,
                destination=unit,
            )
    fields["frame_hex"] = (data + extra).hex()
    fields["frame_bits"] = 8 * (len(data) + len(extra))
    return count, fields


def _fleet_block(symbols, offset: int) -> bytes | None:
    if len(symbols) < offset + 64:
        return None
    raw = np.packbits(symbols[offset : offset + 64]).tobytes()
    # The same 48-bit information field, CRC-15 and even parity as MPT.
    if not _mpt_passes(int.from_bytes(raw)):
        return None
    return raw


def _gps_bits(blocks):
    """Read sdrtrunk LocationReport bit indexes from the checked 48-bit block fields."""
    info = b"".join(block[:6] for block in blocks)
    bits = "".join(f"{byte:08b}" for byte in info)

    def at(index: int) -> int:
        if not 0 <= index < len(bits):
            raise IndexError("GPS field outside checked blocks")
        return int(bits[index])

    def get(first: int, last: int) -> int:
        value = 0
        for index in range(first, last + 1):
            offset = index - 21
            block, within = divmod(offset, 64)
            if block >= len(blocks) or within >= 48:
                raise IndexError("GPS field outside checked blocks")
            value = value << 1 | at(block * 48 + within)
        return value

    def get_info(first: int, last: int) -> int:
        value = 0
        for index in range(first, last + 1):
            value = value << 1 | at(index)
        return value

    return get, get_info


def _gps(blocks):
    """FleetSync 0xF4 GPS coordinates from the public LocationReport layout."""
    get, get_info = _gps_bits(blocks)
    lat_dm, lat_frac = get(221, 236), get(238, 251)
    lon_dm = get(301, 316)
    # Bits 237 and 317 are the skipped hemisphere indicators; the longitude
    # fraction continues in the next block's info bits rather than its CRC.
    lat_south = get(237, 237)
    lon_west = get(317, 317)
    lon_frac = get_info(233, 246)
    lat_deg, lat_min = divmod(lat_dm, 100)
    lon_deg, lon_min = divmod(lon_dm, 100)
    if lat_deg > 90 or lat_min > 59 or lon_deg > 180 or lon_min > 59:
        return None
    latitude = lat_deg + lat_min / 60.0 + lat_frac / 600_000.0
    longitude = lon_deg + lon_min / 60.0 + lon_frac / 600_000.0
    if lat_south:
        latitude = -latitude
    if lon_west:
        longitude = -longitude
    result: dict[str, object] = {
        "latitude": round(latitude, 7),
        "longitude": round(longitude, 7),
        "position_format": "fleetsync-gps",
    }
    speed = get(484, 491)
    fractional = get(492, 499)
    if speed != 0xFF:
        result["speed_kmh"] = round(speed + fractional / 255.0, 2)
    heading = get(353, 365)
    if heading != 0xFFF:
        result["course_deg"] = round(heading / 10.0, 1)
    return result


def _fleet(symbols):
    first = _fleet_block(symbols, 0)
    if first is None:
        return None
    blocks = [first]
    extended_fleet = bool(first[1] & 1)
    command = first[1] & 0xFE
    is_data = command == 0x42
    is_gps = is_data and (first[0] & 0xFE) == 0xF4
    is_status = bool(first[1] & 0x40) and not (first[1] & 0x22)
    text: str | None = None
    destination_fleet: int | None = None

    if extended_fleet or is_data:
        second = _fleet_block(symbols, 64)
        if second is None:
            return None
        blocks.append(second)
        if extended_fleet:
            destination_fleet = second[0] + 99 if second[0] else None
        if is_data:
            paylen = int.from_bytes(second[3:5])
            if paylen > _FLEET_MAX_PAYLOAD:
                return None
            if is_gps:
                for index in range(2, 8):
                    block = _fleet_block(symbols, 64 * index)
                    if block is None:
                        return None
                    blocks.append(block)
            else:
                data_blocks = (paylen + 5) // 6
                payload = bytearray()
                for index in range(data_blocks):
                    block = _fleet_block(symbols, 64 * (2 + index))
                    if block is None:
                        return None
                    blocks.append(block)
                    payload.extend(block[5::-1])
                raw = bytes(payload[:paylen])
                if paylen and all(0x20 <= byte <= 0x7E for byte in raw):
                    text = raw.decode("ascii")

    pair = int.from_bytes(first[3:6])
    raw_all = b"".join(blocks)
    fields: dict[str, object] = {
        "type": "fleet signalling",
        "frame_hex": raw_all.hex(),
        "frame_bits": 64 * len(blocks),
        "flags": int.from_bytes(first[:2]),
        "fleet": first[2] + 99 if first[2] else None,
        "source": (pair >> 12) + 999 if pair >> 12 else None,
        "destination": (pair & 4095) + 999 if pair & 4095 else None,
    }
    if extended_fleet:
        fields["destination_fleet"] = destination_fleet
    if is_status:
        fields["status"] = first[0] >> 1
    if is_data:
        if is_gps:
            fields["payload_hex"] = b"".join(block[:6] for block in blocks[1:]).hex()
            if (gps := _gps(blocks)) is not None:
                fields.update(gps)
        elif paylen:
            fields["payload_hex"] = raw.hex()
    if text is not None:
        fields["text"] = text
    return 64 * len(blocks), fields


def bursts(iq, rate):
    """Checked rows with start samples on the 12 kHz discriminator clock."""
    if len(iq) < rate * 96 // 1200:
        return
    # Correlate the two tones over one symbol on each possible sampling phase.
    # Work on the discriminator, so a constant tuning error becomes DC.
    audio = signal.resample_poly(np.angle(iq[1:] * iq[:-1].conj()), AUDIO, rate)
    audio -= audio.mean()
    clock = 2j * np.pi * np.arange(_SPS) / AUDIO
    mark, space = (abs(np.convolve(audio, np.exp(clock * hz), "valid")) for hz in (1200, 1800))
    decisions = (mark > space).astype(np.uint8)
    hits = []
    for phase in range(_SPS):
        stream = decisions[phase::_SPS]
        raw = stream.tobytes()
        for sync, length, mode, check, parse in (
            (_HOLD, 112, "mdc1200", "CRC16 and convolutional parity", _mdc),
            (_FLEET, 64, "fleetsync", "CRC15 and even parity", _fleet),
        ):
            pos = raw.find(sync)
            while pos >= 0 and pos + len(sync) + length <= len(raw):
                begin = pos + len(sync)
                if frame := parse(stream[begin:]):
                    size, fields = frame
                    start = pos * _SPS + phase
                    span = slice(start, start + (len(sync) + size) * _SPS, _SPS)
                    score = float(np.mean(abs(mark[span] - space[span])))
                    hits.append(
                        (start - (_SPS if mode == "mdc1200" else 0), score, mode, check, fields)
                    )
                pos = raw.find(sync, pos + 1)
    hits.sort(key=lambda hit: hit[0])
    while hits:
        edge = hits[0][0] + _SPS
        yield max((hit for hit in hits if hit[0] < edge), key=lambda hit: hit[1])
        hits = [hit for hit in hits if hit[0] >= edge]

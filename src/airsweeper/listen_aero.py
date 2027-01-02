"""The file-only SatDump Aero adapter contract and clear signal-unit parser.

The adapter built against SatDump 9fee079 reads 50 kS/s cf32 from `in.f32`
with mode `inmarsat_aero_12` and emits aligned 12-octet units in `.frm` files.
It stops before SatDump's application and audio parsing. A stock `satdump`
command is not a substitute for this adapter.

Each complete unit is checked with CRC-16 and kept with its bytes. AES system
table index broadcasts, user-data signal units and the ACARS payloads they
carry are decoded; application fields use the optional ACARS helper.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

from airsweeper.decoder_programs import find
from airsweeper.listen_readers import ReaderError

MODE = "inmarsat-aero-1200"
PIPELINE = "inmarsat_aero_12"
PROGRAM = "satframe"
SAMPLE_RATE = 50_000
INPUT = "in.f32"

# The source adapter ran under this socket denial. Install it in a fresh
# interpreter before starting the adapter, never in the threaded worker.
_NO_NETWORK = """
import ctypes as c
import errno
import os
import sys

lib = c.CDLL('libseccomp.so.2')
lib.seccomp_init.restype = c.c_void_p
lib.seccomp_init.argtypes = [c.c_uint32]
lib.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]
lib.seccomp_rule_add.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint]
lib.seccomp_load.argtypes = [c.c_void_p]
ctx = lib.seccomp_init(0x7FFF0000)  # allow by default
number = lib.seccomp_syscall_resolve_name(b'socket')
if not ctx or number < 0 or lib.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, number, 0):
    raise RuntimeError('could not prepare offline Aero sandbox')
if lib.seccomp_load(ctx):
    raise RuntimeError('could not apply offline Aero sandbox')
os.execv(sys.argv[1], sys.argv[1:])
"""

_UNIT = 12
_RATE = 1_200
_PACKET_NAMES = {
    0x00: "Reserved 0x00",
    0x01: "Fill-in Signal Unit",
    0x02: "AES System Table Broadcast (GES Psmc and Rsmc channels PARTIAL)",
    0x03: "AES System Table Broadcast (Beam Identification PARTIAL)",
    0x04: "AES System Table Broadcast (GES Beam Support PARTIAL)",
    0x05: "AES System Table Broadcast (GES Psmc and Rsmc channels COMPLETE)",
    0x06: "AES System Table Broadcast (Beam Identification COMPLETE)",
    0x07: "AES System Table Broadcast (GES Beam Support COMPLETE)",
    0x08: "System Broadcast Selective Release",
    0x09: "System Broadcast Universal Time",
    0x0A: "AES System Table Broadcast (Index)",
    0x0B: "AES System Table Broadcast (Satellite Identification PARTIAL)",
    0x0C: "AES System Table Broadcast (Satellite Identification COMPLETE)",
    0x0D: "AES System Table Broadcast (2nd Series Of GES Psmc and Rsmc channels COMPLETE)",
    0x0E: "Reserved 0x0E",
    0x10: "Log-On Request",
    0x11: "Log-On Confirm",
    0x12: "Log Control (P Channel) Log-Off Request",
    0x13: "Log Control (P Channel) Log-On Reject",
    0x14: "Log Control (P Channel) Log-On Interrogation",
    0x15: "Log-On Log-Off Acknowledge (P Channel)",
    0x16: "Log Control (P Channel) Log-On Prompt",
    0x17: "Log Control (P Channel) Data Channel Reassignment",
    0x20: "General Access Request Telephone / Call Announcement",
    0x21: "Call Information Service Address",
    0x22: "Access Request Data (R/T Channel)",
    0x23: "Abbreviated Access Request Telephone",
    0x28: "Data EIRP Table Broadcast COMPLETE",
    0x29: "Data EIRP Table Broadcast PARTIAL",
    0x30: "Call Progress",
    0x31: "C Channel Assignment Distress",
    0x32: "C Channel Assignment Flight Safety",
    0x33: "C Channel Assignment Other Safety",
    0x34: "C Channel Assignment Non Safety",
    0x40: "P/R Channel Control (ISU)",
    0x41: "T Channel Control (ISU)",
    0x50: "Unsolicited Reservation",
    0x51: "T Channel Assignment",
    0x53: "Reservation Forthcoming (RFC)",
    0x60: "Telephony Acknowledge (P/C or R Channel)",
    0x61: "Request For Acknowledgement (RQA) (P Channel)",
    0x62: "Acknowledge (RACK / TACK P Channel, PACK R Channel)",
    0x71: "User Data (ISU) RLS (P/T Channel)",
    0x72: "Retransmission Header (RTX) (P/T Channel)",
    0x74: "User Data (3 Octet LSDU) RLS (P/T Channel)",
    0x76: "User Data (4 Octet LSDU) RLS (P/T Channel)",
    0x80: "Broadcast Reserved",
    0x81: "AES System Table Broadcast Spot Beam Series GES P/R Channel PARTIAL",
    0x82: "AES System Table Broadcast Spot Beam Series GES Beam Support PARTIAL",
    0x83: "AES System Table Broadcast Spot Beam Series GES P/R Channel COMPLETE",
    0x84: "AES System Table Broadcast Spot Beam Series GES Beam Support COMPLETE",
    0x85: "AES System Table Broadcast Spot Beam Series Index",
    0x86: "AES System Table Broadcast Spot Beam Series Satellite/Beam ID PARTIAL",
    0x87: "AES System Table Broadcast Spot Beam Series Satellite/Beam ID COMPLETE",
    0x88: "AES System Table Broadcast (2nd Series Of GES P/R channel COMPLETE)",
}
_SSU = 0xC0
_ISU = 0x71
_SYSTEM_TABLE_INDEX = 0x0A


def offline_command(args: list[str]) -> list[str]:
    """Run a trusted local adapter with socket creation blocked, or fail closed."""
    if sys.platform != "linux":
        raise ReaderError("the file-only Aero adapter needs Linux and libseccomp")
    executable = find(PROGRAM)
    if executable is None:
        raise ReaderError("satframe, the file-only SatDump Aero adapter, is required on PATH")
    return [
        sys.executable,
        "-I",
        "-S",
        "-c",
        _NO_NETWORK,
        str(Path(executable).absolute()),
        *args[1:],
    ]


def count_output(folder: Path) -> int:
    """Count checks in each regular output file without combining partial units."""
    count = 0
    for path in folder.rglob("*.frm"):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as frames:
            count += count_signal_units(frames, bit_rate=_RATE)
    return count


def _crc(data: bytes) -> int:
    value = 0xFFFF
    for octet in data:
        value ^= octet
        for _ in range(8):
            value = (value >> 1) ^ (0x8408 if value & 1 else 0)
    return value ^ 0xFFFF


def iter_units(frames: BinaryIO, *, bit_rate: int = _RATE) -> Iterator[bytes]:
    """Yield complete CRC-16-verified 12-octet Aero signal units."""
    if bit_rate != _RATE:
        raise ValueError("only 1200 bit/s Aero signal units are supported")
    while len(unit := frames.read(_UNIT)) == _UNIT:
        if _crc(unit[:10]) == int.from_bytes(unit[10:], "little"):
            yield unit


def verified_units(folder: Path) -> Iterator[bytes]:
    """Yield verified units from every regular `.frm` file in path order."""
    for path in sorted(folder.rglob("*.frm")):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as frames:
            yield from iter_units(frames)


def count_signal_units(frames: BinaryIO, *, bit_rate: int) -> int:
    """Count CRC-16 passes on complete units, never returning the unit bytes.

    Pass the aligned file from the offline front end for a channel already
    selected as 1200 bit/s Aero. This is not a waveform recogniser or evidence
    that a channel has that bit rate.
    """
    return sum(1 for _ in iter_units(frames, bit_rate=bit_rate))


def _packet_name(packet_id: int) -> str:
    if packet_id & _SSU == _SSU:
        return "Subsequent Signal Unit (SSU)"
    return _PACKET_NAMES.get(packet_id, f"Unknown 0x{packet_id:02X}")


def _odd_parity(byte: int) -> bool:
    return byte.bit_count() % 2 == 1


_BLOCK_IDS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _next_block_id(block_id: str) -> str | None:
    if len(block_id) != 1 or block_id.upper() not in _BLOCK_IDS:
        return None
    following = _BLOCK_IDS[(_BLOCK_IDS.index(block_id.upper()) + 1) % len(_BLOCK_IDS)]
    return following.lower() if block_id.islower() else following


def _parse_acars(payload: bytes) -> dict | None:
    """Parse one checked Aero ACARS block without decoding its application."""
    if len(payload) <= 16 or payload[:2] != b"\xff\xff":
        return None
    size = len(payload)
    if not all(_odd_parity(byte) for byte in payload[4:11]):
        return None
    has_text = payload[15] == 0x02
    text_bytes = payload[16 : size - 4] if has_text else b""
    if has_text and not all(_odd_parity(byte) for byte in text_bytes):
        return None
    mode = chr(payload[3] & 0x7F)
    registration = "".join(chr(byte & 0x7F) for byte in payload[4:11])
    ack_byte = payload[11] & 0x7F
    label = chr(payload[12] & 0x7F) + chr(payload[13] & 0x7F)
    block_id = chr(payload[14] & 0x7F)
    if not (mode.isprintable() and label.isprintable() and block_id.isprintable()):
        return None
    tail = registration.lstrip(".").strip()
    if not re.fullmatch(r"[A-Z0-9-]+", tail):
        return None
    if not (chr(ack_byte).isprintable() or ack_byte in (0x06, 0x15)):
        return None
    ack = {0x06: "^", 0x15: "NAK"}.get(ack_byte, chr(ack_byte))
    text = "".join("<DEL>" if (byte & 0x7F) == 0x7F else chr(byte & 0x7F) for byte in text_bytes)
    fields = {
        "direction": "uplink",
        "mode": mode,
        "registration": tail,
        "ack": ack,
        "label": label,
        "block_id": block_id,
        "more": payload[size - 4] == 0x97,
        "parties": [{"role": "receiver", "scheme": "registration", "value": tail}],
    }
    if text:
        fields["text"] = text
    return fields


def _decode_acars(fields: dict) -> tuple[dict, bool]:
    """Decode a checked ACARS application from a complete block or chain."""
    if not fields.get("text"):
        return fields, False
    from airsweeper import listen_acars_apps

    app, opaque = listen_acars_apps.packet_application(fields)
    if opaque:
        fields.pop("text", None)
        return fields, True
    if app is not None:
        fields.update(app)
        if app["application"] == "adsc" and (fix := listen_acars_apps.adsc_fix(app["arinc622"])):
            fields.update(fix, position_format="aero")
    return fields, False


def _acars(payload: bytes) -> tuple[dict, bool] | None:
    """Parse one complete Aero ACARS payload, returning fields and opacity."""
    fields = _parse_acars(payload)
    if fields is None:
        return None
    return _decode_acars(fields)


class _AcarsChain:
    """Consecutive ACARS blocks of one message, held until the ETX block."""

    def __init__(self, fields: dict, context: _Message) -> None:
        self.block_id = fields["block_id"]
        self.text = fields.get("text", "")
        self.rows = list(context.rows)
        self.contexts = [context]

    def append(self, fields: dict, context: _Message) -> None:
        self.block_id = fields["block_id"]
        self.text += fields.get("text", "")
        self.rows.extend(context.rows)
        self.contexts.append(context)


class _Message:
    """One user-data message and the signal units buffered for it."""

    def __init__(self, isu: dict, row: dict) -> None:
        self.isu = isu
        self.ssu: list[bytes] = []
        self.invalid = False
        self.rows: list[dict] = [row]
        self.message_rows: list[dict] = [row]


class Parser:
    """Reassemble user-data signal units and decode their clear contents."""

    def __init__(self) -> None:
        self._contexts: dict[tuple[int, int, int, int], _Message] = {}
        self._acars: dict[tuple[str, str, str, str], _AcarsChain] = {}
        self._last: _Message | None = None

    def _forget(self, key: tuple[int, int, int, int], context: _Message) -> None:
        self._contexts.pop(key, None)
        if self._last is context:
            last = next(reversed(self._contexts), None)
            self._last = self._contexts[last] if last is not None else None

    def _flush_context(self, context: _Message) -> list[dict]:
        for row in context.message_rows:
            row.pop("payload_hex", None)
            row.pop("text", None)
            row["incomplete"] = True
        return context.rows

    def _withhold_context(self, context: _Message) -> None:
        """Keep clear unit headers but withhold every payload octet of one message."""
        for row in context.message_rows:
            raw = row.pop("frame_hex", None)
            if raw:
                header_octets = 8 if row["variant"] == "user-data-isu" else 2
                row["header_hex"] = raw[: header_octets * 2]
            row.pop("payload_hex", None)
            row.pop("text", None)
            row["protected"] = True

    def _final_payload(self, context: _Message) -> bytes:
        isu_data = context.isu["user_data"]
        last_len = min(context.isu["no_of_bytes_in_last_su"], 8)
        return isu_data + b"".join(context.ssu[:-1]) + context.ssu[-1][:last_len]

    def _finish(self, context: _Message, final_row: dict) -> list[dict]:
        if context.invalid:
            return self._flush_context(context)
        payload = self._final_payload(context)
        fields = _parse_acars(payload)
        if fields is None:
            final_row["payload_hex"] = payload.hex()
            return context.rows
        final_row["payload_hex"] = payload.hex()
        key = (
            fields["direction"],
            fields["registration"],
            fields["label"],
            fields["mode"],
        )
        out: list[dict] = []
        pending = self._acars.get(key)
        if pending is not None and fields["block_id"] != _next_block_id(pending.block_id):
            self._acars.pop(key)
            out.extend(pending.rows)
            pending = None
        if fields["more"]:
            final_row.update(fields)
            if pending is None:
                self._acars[key] = _AcarsChain(fields, context)
            else:
                pending.append(fields, context)
            return out
        if pending is None:
            fields, opaque = _decode_acars(fields)
            if opaque:
                self._withhold_context(context)
            final_row.update(fields)
            return out + context.rows
        self._acars.pop(key)
        combined = pending.text + fields.get("text", "")
        if combined:
            fields["text"] = combined
        fields, opaque = _decode_acars(fields)
        if opaque:
            for earlier in pending.contexts:
                self._withhold_context(earlier)
            self._withhold_context(context)
        final_row.update(fields)
        return out + pending.rows + context.rows

    def _find(
        self, q_no: int, ref_no: int, seq_no: int
    ) -> tuple[tuple[int, int, int, int], _Message] | None:
        matches = [
            (key, context)
            for key, context in self._contexts.items()
            if context.isu["q_no"] == q_no and context.isu["ref_no"] == ref_no
        ]
        if len(matches) > 1:
            expected = [
                pair
                for pair in matches
                if not pair[1].invalid and seq_no + 1 == pair[1].isu["remaining"]
            ]
            if len(expected) == 1:
                matches = expected
        if matches:
            return matches[0]
        return None

    def feed(self, unit: bytes) -> list[dict]:
        """Return zero or more rows after one CRC-16-verified signal unit."""
        packet_id = unit[0]
        if packet_id == _SYSTEM_TABLE_INDEX:
            variant = "system-table-index"
        elif packet_id == _ISU:
            variant = "user-data-isu"
        elif packet_id & _SSU == _SSU:
            variant = "user-data-ssu"
        elif packet_id == 0x01:
            variant = "fill-in"
        else:
            variant = "signal-unit"
        fields: dict = {
            "type": "aero",
            "variant": variant,
            "packet_type": packet_id,
            "packet_name": _packet_name(packet_id),
            "frame_hex": unit.hex(),
        }
        if packet_id == _SYSTEM_TABLE_INDEX:
            fields.update(
                revision_number=unit[1],
                initial_seq_no_of_a2_31_partial=unit[2] >> 2,
                initial_seq_no_of_a2_32_33_partial=unit[3] >> 2,
                initial_seq_no_of_a2_34_partial=unit[4] >> 2,
                initial_seq_no_of_a2_31_complete=unit[5] >> 2,
                initial_seq_no_of_a2_32_33_complete=unit[6] >> 2,
                initial_seq_no_of_a2_34_complete=unit[7] >> 2,
                has_eirp_table_complete=bool((unit[2] >> 1) & 1),
                has_eirp_table_partial=bool((unit[3] >> 1) & 1),
                has_spot_beam_series=bool(unit[9] & 1),
            )
            if self._contexts and self._last is not None:
                self._last.rows.append(fields)
                return []
            return [fields]
        if packet_id == _ISU:
            out: list[dict] = []
            seq_no = unit[6] & 0x3F
            isu = {
                "aes_id": int.from_bytes(unit[1:4], "big"),
                "ges_id": unit[4],
                "q_no": unit[5] >> 4,
                "ref_no": unit[5] & 0xF,
                "seq_no": seq_no,
                "remaining": seq_no,
                "no_of_bytes_in_last_su": unit[7] >> 4,
                "user_data": unit[8:10],
            }
            fields.update(
                aes_id=isu["aes_id"],
                ges_id=isu["ges_id"],
                q_no=isu["q_no"],
                ref_no=isu["ref_no"],
                seq_no=isu["seq_no"],
                no_of_bytes_in_last_su=isu["no_of_bytes_in_last_su"],
            )
            key = (isu["aes_id"], isu["ges_id"], isu["q_no"], isu["ref_no"])
            if previous := self._contexts.get(key):
                self._forget(key, previous)
                out.extend(self._flush_context(previous))
            context = _Message(isu, fields)
            context.invalid = isu["no_of_bytes_in_last_su"] > 8
            self._contexts[key] = context
            self._last = context
            return out
        if packet_id & _SSU == _SSU:
            seq_no = unit[0] & 0x3F
            q_no, ref_no = unit[1] >> 4, unit[1] & 0xF
            fields.update(seq_no=seq_no, q_no=q_no, ref_no=ref_no)
            found = self._find(q_no, ref_no, seq_no)
            if found is None:
                fields["incomplete"] = True
                return [fields]
            key, context = found
            context.rows.append(fields)
            context.message_rows.append(fields)
            self._last = context
            matched = (
                not context.invalid
                and q_no == context.isu["q_no"]
                and ref_no == context.isu["ref_no"]
                and seq_no + 1 == context.isu["remaining"]
            )
            if not matched:
                context.invalid = True
                if seq_no == 0:
                    self._forget(key, context)
                    return self._flush_context(context)
                return []
            context.isu["remaining"] -= 1
            context.ssu.append(unit[2:10])
            if context.isu["remaining"] == 0:
                if seq_no == 0:
                    self._forget(key, context)
                    return self._finish(context, fields)
                context.invalid = True
                self._forget(key, context)
                return self._flush_context(context)
            return []
        if self._contexts and self._last is not None:
            self._last.rows.append(fields)
            return []
        return [fields]

    def flush(self) -> list[dict]:
        """Return buffered rows for an incomplete message at the end of input."""
        rows: list[dict] = []
        for context in self._contexts.values():
            rows.extend(self._flush_context(context))
        for chain in self._acars.values():
            rows.extend(chain.rows)
        self._contexts.clear()
        self._acars.clear()
        self._last = None
        return rows


def parse_output(folder: Path) -> Iterator[dict]:
    """Yield one parsed row for every verified signal unit in a folder."""
    parser = Parser()
    for unit in verified_units(folder):
        yield from parser.feed(unit)
    yield from parser.flush()

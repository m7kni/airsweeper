"""The file-only SatDump Aero adapter contract and clear signal-unit checks.

The adapter built against SatDump 9fee079 reads 50 kS/s cf32 from `in.f32`
with mode `inmarsat_aero_12` and emits aligned 12-octet units in `.frm` files.
It stops before SatDump's application and audio parsing. A stock `satdump`
command is not a substitute for this adapter.
"""

from __future__ import annotations

import sys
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


def count_signal_units(frames: BinaryIO, *, bit_rate: int) -> int:
    """Count CRC-16 passes on complete units, never returning the unit bytes.

    Pass the aligned file from the offline front end for a channel already
    selected as 1200 bit/s Aero. This is not a waveform recogniser or evidence
    that a channel has that bit rate.
    """
    if bit_rate != _RATE:
        raise ValueError("only 1200 bit/s Aero signal units are supported")
    count = 0
    while len(unit := frames.read(_UNIT)) == _UNIT:
        count += _crc(unit[:10]) == int.from_bytes(unit[10:], "little")
    return count

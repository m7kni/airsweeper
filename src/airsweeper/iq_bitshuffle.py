"""Lossless ci16_le copies with a one-second index and plain SigMF metadata in the footer.

Zstd payloads contain bit planes, not ordinary SigMF samples. The distinct .iqz suffix
keeps these copies out of the path of existing SigMF and concatenated Zstd readers.
"""

import json
from collections.abc import Iterator
from compression import zstd
from dataclasses import dataclass
from itertools import pairwise
from typing import BinaryIO

import numpy as np

# Sign extension repeats whole planes on a 12 or 14 bit ADC. Put them first, before
# Zstd's fast match finder starts skipping over the random low bits. Unpacking to
# one byte per bit takes at most 1 MiB each for the input and transposed bits.
_BLOCK = 128 * 1024
_END = b"IQZ1"
_MAX_FOOTER = 16 << 20


def _transpose(raw: bytes, *, inverse: bool) -> bytes:
    """Group like bits, high bit first. Leave fewer than eight final words verbatim."""
    out = bytearray()
    stop = len(raw) - len(raw) % 16
    for start in range(0, stop, _BLOCK):
        width = min(_BLOCK, stop - start)
        data = np.frombuffer(raw, np.uint8, width, start)
        bits = np.unpackbits(data, bitorder="little")
        rows = bits.reshape(16, -1)[::-1].T if inverse else bits.reshape(-1, 16).T[::-1]
        out.extend(np.packbits(rows.ravel(), bitorder="little").tobytes())
    out.extend(raw[stop:])
    return bytes(out)


@dataclass(frozen=True, slots=True)
class FrameIndex:
    """Absolute byte offsets including the end, and sample counts in complex pairs."""

    offsets: tuple[int, ...]
    rate_hz: int
    samples: int

    def read_second(self, source: BinaryIO, second: int) -> bytes:
        """Read just one indexed frame as ci16_le, including a possible short last second."""
        return b"".join(self.blocks(source, second))

    def blocks(self, source: BinaryIO, second: int) -> Iterator[bytes]:
        """Restore one frame at a time, yielding whole bit planes and the short tail."""
        if not 0 <= second < len(self.offsets) - 1:
            raise IndexError(second)
        start, end = self.offsets[second : second + 2]
        expected = min(self.rate_hz, self.samples - second * self.rate_hz)
        if end - start > expected * 5 + 1024:
            raise ValueError(f"oversized frame at second {second}")
        source.seek(start)
        decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 27})
        packed_left = end - start
        remaining = expected * 4
        plane = bytearray()
        while not decoder.eof:
            chunk = b""
            if decoder.needs_input:
                size = min(packed_left, _BLOCK)
                if not size:
                    raise ValueError(f"incomplete frame at second {second}")
                chunk = source.read(size)
                if len(chunk) != size:
                    raise ValueError(f"short read at second {second}")
                packed_left -= size
            part = decoder.decompress(chunk, min(_BLOCK - len(plane), remaining + 1))
            remaining -= len(part)
            if remaining < 0:
                raise ValueError(f"wrong sample count at second {second}")
            plane.extend(part)
            if len(plane) == _BLOCK:
                yield _transpose(bytes(plane), inverse=True)
                plane.clear()
        if remaining or packed_left or decoder.unused_data:
            raise ValueError(f"wrong sample count at second {second}")
        if plane:
            yield _transpose(bytes(plane), inverse=True)


def write_frames(target: BinaryIO, raw: bytes, rate_hz: int) -> FrameIndex:
    """Write independent one-second Zstd frames without scaling or changing the input."""
    if rate_hz <= 0 or len(raw) % 4:
        raise ValueError("expected a positive sample rate and whole ci16_le pairs")
    offsets = [target.tell()]
    size = rate_hz * 4
    for start in range(0, len(raw), size):
        shuffled = _transpose(raw[start : start + size], inverse=False)
        packed = zstd.compress(shuffled, 1)
        if target.write(packed) != len(packed):
            raise OSError("short write of compressed IQ")
        offsets.append(target.tell())
    return FrameIndex(tuple(offsets), rate_hz, len(raw) // 4)


def finish(target: BinaryIO, offsets: list[int], metadata: dict) -> None:
    """Append the offsets (including the end) and metadata for the unshuffled pair."""
    footer = json.dumps({"offsets": offsets, "metadata": metadata}, separators=(",", ":")).encode()
    if len(footer) > _MAX_FOOTER:
        raise ValueError("IQZ metadata too large")
    target.write(footer)
    target.write(len(footer).to_bytes(4, "little") + _END)


def read_index(source: BinaryIO) -> tuple[FrameIndex, dict]:
    """Locate every second without decompressing the preceding frames."""
    end = source.seek(0, 2)
    if end < 8:
        raise ValueError("missing IQZ footer")
    source.seek(end - 8)
    length = int.from_bytes(source.read(4), "little")
    if source.read(4) != _END or not 0 < length <= min(end - 8, _MAX_FOOTER):
        raise ValueError("invalid IQZ footer")
    start = end - length - 8
    source.seek(start)
    document = json.loads(source.read(length))
    metadata = document["metadata"]
    info = metadata["global"]
    offsets = tuple(document["offsets"])
    rate, samples = info["core:sample_rate"], info["airsweeper:samples"]
    if (
        info["core:datatype"] != "ci16_le"
        or type(rate) is not int
        or not 1000 <= rate <= 1_000_000_000
        or type(samples) is not int
        or samples <= 0
        or len(offsets) != (samples + rate - 1) // rate + 1
        or offsets[0] != 0
        or offsets[-1] != start
        or not all(type(n) is int for n in offsets)
        or any(first >= stop for first, stop in pairwise(offsets))
        or not info.get("core:sha512")
    ):
        raise ValueError("invalid IQZ index")
    return FrameIndex(offsets, rate, samples), metadata

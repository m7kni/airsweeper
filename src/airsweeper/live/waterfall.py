"""Binary live waterfall rows and a one-row buffer for each asynchronous sender.

One binary message carries one row. The 24-byte little-endian header is
``ASWF`` (4 bytes), version (u8, 1), codec (u8, 0 raw or 1 Zstd), bin count
(u16, 1 to 16384), sequence (u32), centre Hz (u64, at most 2**53 - 1), and
sample rate Hz (u32, positive). The producer counts rows modulo 2**32 per
stream, before any sender drops them. A new stream starts a new count.

The payload is peak bins followed by mean bins. Each byte is dBFS plus 255,
clipped to 0 through 255. Bin i is at centre + (i - count // 2) * rate / count,
so the first bin is the lowest frequency and the middle bin is at centre.
Codec 1 wraps both planes in one dictionary-free Zstd frame (32 KiB window at
most) and is used only if it is smaller than the raw payload. Each message
can be decoded on its own after a dropped row or a retune.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from compression import zstd
from dataclasses import dataclass
from struct import Struct

_HEADER = Struct("<4sBBHIQI")
_MAGIC = b"ASWF"
_VERSION = 1
_RAW, _ZSTD = 0, 1
_MAX_BINS = 16_384
_WINDOW_LOG = 15


@dataclass(frozen=True, slots=True)
class WaterfallFrame:
    """A decoded row. Subtract 255 from each byte in either plane to read dBFS."""

    sequence: int
    centre_hz: int
    rate_hz: int
    peak: bytes
    mean: bytes


def encode_frame(
    *, sequence: int, centre_hz: int, rate_hz: int, peak_db: Sequence[int], mean_db: Sequence[int]
) -> bytes:
    """Pack integer dBFS planes once, for reuse by all senders on this stream."""
    count = len(peak_db)
    if len(mean_db) != count:
        raise ValueError("waterfall planes must have the same bin count")
    _check_header(count, centre_hz, rate_hz)
    if not 0 <= sequence < 2**32:
        raise ValueError("waterfall sequence is outside uint32")
    raw = _quantise(peak_db) + _quantise(mean_db)
    packed = zstd.compress(raw, level=1)
    codec, payload = (_ZSTD, packed) if len(packed) < len(raw) else (_RAW, raw)
    return _HEADER.pack(_MAGIC, _VERSION, codec, count, sequence, centre_hz, rate_hz) + payload


def _quantise(levels: Sequence[int]) -> bytes:
    return bytes(min(255, max(0, db + 255)) for db in levels)


def _check_header(count: int, centre_hz: int, rate_hz: int) -> None:
    if not 1 <= count <= _MAX_BINS:
        raise ValueError("waterfall bin count is out of range")
    if not (0 <= centre_hz < 2**53 and 0 < rate_hz < 2**32):
        raise ValueError("waterfall tuning is out of range")


def decode_frame(message: bytes) -> WaterfallFrame:
    """Read one complete row, rejecting unknown formats and malformed payloads."""
    if len(message) < _HEADER.size:
        raise ValueError("waterfall header is incomplete")
    magic, version, codec, count, sequence, centre, rate = _HEADER.unpack_from(message)
    if magic != _MAGIC or version != _VERSION or codec not in (_RAW, _ZSTD):
        raise ValueError("unknown waterfall format")
    _check_header(count, centre, rate)
    size = 2 * count
    length = len(message) - _HEADER.size
    if codec == _ZSTD:
        if not 0 < length < size:
            raise ValueError("invalid waterfall Zstd length")
        decoder = zstd.ZstdDecompressor(
            options={zstd.DecompressionParameter.window_log_max: _WINDOW_LOG}
        )
        try:
            raw = decoder.decompress(memoryview(message)[_HEADER.size :], max_length=size + 1)
        except zstd.ZstdError as error:
            raise ValueError("invalid waterfall Zstd payload") from error
        if len(raw) != size or not decoder.eof or decoder.unused_data:
            raise ValueError("invalid waterfall Zstd payload")
    else:
        if length != size:
            raise ValueError("wrong waterfall payload length")
        raw = message[_HEADER.size :]
    return WaterfallFrame(sequence, centre, rate, raw[:count], raw[count:])


class LatestFrame:
    """Keep only the newest pending row per client, on the sender's event loop.

    Use one receiver per buffer. Wait for the transport to send each row before
    receiving the next, so nothing in front of the transport can build up.
    """

    def __init__(self) -> None:
        self._ready = asyncio.Event()
        self._pending: bytes | None = None
        self._closed = False

    def offer(self, message: bytes) -> None:
        """Replace any pending row without waiting for this client."""
        if not self._closed:
            self._pending = message
            self._ready.set()

    async def receive(self) -> bytes | None:
        """Take the newest pending row, or return None once closed."""
        await self._ready.wait()
        if self._closed:
            return None
        message, self._pending = self._pending, None
        self._ready.clear()
        return message

    def close(self) -> None:
        """Discard any pending row and wake a waiting receiver."""
        self._closed = True
        self._pending = None
        self._ready.set()

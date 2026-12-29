from __future__ import annotations

import asyncio
import struct
from compression import zstd

import numpy as np
import pytest

from airsweeper.live import dsp, waterfall
from airsweeper.synth.base import fm


def test_binary_row_preserves_the_burst_and_its_mean() -> None:
    rate, centre = 2_400_000, 5_800_000_123
    offset = -rate * 3 // 32
    iq = np.zeros(rate // 20, dtype=np.complex64)
    burst = fm(np.full(rate // 200, float(offset)), rate)
    iq[-len(burst) :] = 0.25 * burst
    peak, mean = dsp.spectrum_levels(iq)
    message = waterfall.encode_frame(
        sequence=0x01020304, centre_hz=centre, rate_hz=rate, peak_db=peak, mean_db=mean
    )

    # Read the published wire layout independently, like a client written in another language.
    header = struct.unpack_from("<4sBBHIQI", message)
    assert header == (b"ASWF", 1, 1, 2048, 0x01020304, centre, rate)
    bins = zstd.decompress(message[24:])
    peak_bins, mean_bins = bins[:2048], bins[2048:]
    carrier = peak_bins.index(max(peak_bins))
    assert centre + (carrier - 1024) * rate / 2048 == centre + offset
    assert -13 <= peak_bins[carrier] - 255 <= -11  # amplitude 0.25 of full scale
    assert -24 <= mean_bins[carrier] - 255 <= -20  # the burst occupies a tenth of the row
    assert waterfall.decode_frame(message) == waterfall.WaterfallFrame(
        0x01020304, centre, rate, peak_bins, mean_bins
    )


def test_tiny_row_uses_raw_bytes_and_clips_outside_the_scale() -> None:
    message = waterfall.encode_frame(
        sequence=7,
        centre_hz=1_000_001,
        rate_hz=2_001,
        peak_db=[-300, -128, 12],
        mean_db=[-255, -150, -1],
    )
    assert struct.unpack_from("<4sBBHIQI", message) == (b"ASWF", 1, 0, 3, 7, 1_000_001, 2_001)
    assert message[24:] == bytes([0, 127, 255, 0, 105, 254])
    assert waterfall.decode_frame(message).mean == bytes([0, 105, 254])
    with pytest.raises(ValueError, match="payload length"):
        waterfall.decode_frame(message + b"\x00")


@pytest.mark.parametrize("codec, count", [(2, 1024), (1, 0), (1, 16_385)])
def test_reader_rejects_unsupported_header_fields(codec: int, count: int) -> None:
    message = struct.pack("<4sBBHIQI", b"ASWF", 1, codec, count, 0, 1_000_000, 250_000)
    with pytest.raises(ValueError):
        waterfall.decode_frame(message)


@pytest.mark.parametrize("damage", ["short", "long", "truncated", "second frame", "not Zstd"])
def test_reader_rejects_malformed_zstd(damage: str) -> None:
    header = struct.pack("<4sBBHIQI", b"ASWF", 1, 1, 1024, 0, 1_000_000, 250_000)
    packed = zstd.compress(b"\x60" * 2048)
    bad = {
        "short": zstd.compress(b"\x60" * 2047),
        "long": zstd.compress(b"\x60" * 32_768),
        "truncated": packed[:-1],
        "second frame": packed + zstd.compress(b""),
        "not Zstd": b"\x00" * 20,
    }
    with pytest.raises(ValueError, match="Zstd payload"):
        waterfall.decode_frame(header + bad[damage])


def test_slow_sender_skips_stale_rows_without_delaying_other_senders() -> None:
    def row(sequence: int) -> bytes:
        return waterfall.encode_frame(
            sequence=sequence, centre_hz=1_000_000, rate_hz=250_000, peak_db=[-12], mean_db=[-22]
        )

    async def stream() -> None:
        async with asyncio.timeout(5):
            fast, slow = waterfall.LatestFrame(), waterfall.LatestFrame()
            slow.offer(row(0))
            assert await slow.receive() == row(0)
            for sequence in range(1, 5):  # slow is still sending row 0
                message = row(sequence)
                slow.offer(message)
                fast.offer(message)
                assert await fast.receive() == message
            assert await slow.receive() == row(4)

            waiting = asyncio.create_task(fast.receive())
            await asyncio.sleep(0)  # let the new receive wait for a row or closure
            assert not waiting.done()
            fast.close()
            assert await waiting is None

            slow.offer(row(5))
            slow.close()
            slow.offer(row(6))
            assert await slow.receive() is None

    asyncio.run(stream())

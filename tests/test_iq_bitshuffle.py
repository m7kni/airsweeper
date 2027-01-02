"""Exercise the proposed IQ codec on invented, sign-extended ADC noise."""

from compression import zstd
from io import BytesIO
from pathlib import Path
from time import process_time

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.iq_bitshuffle import read_index, write_frames
from airsweeper.sigmf import Meta, archive, meta_path, read_meta, write_meta
from airsweeper.storage import Folder
from airsweeper.synth.base import random_bits


def adc_noise(bits: int, samples: int) -> bytes:
    rng = np.random.default_rng(645)
    words = np.packbits(random_bits(rng, 32 * samples)).view("<i2")
    return (words >> (16 - bits)).astype("<i2").tobytes()


@pytest.mark.parametrize("bits", [12, 14])
def test_lossless_seek_and_size(bits: int) -> None:
    rate = 192_003
    raw = adc_noise(bits, 2 * rate + 517)
    seconds = [raw[i : i + rate * 4] for i in range(0, len(raw), rate * 4)]
    start = process_time()
    plain = sum(len(zstd.compress(frame, 1)) for frame in seconds)
    baseline_cpu = process_time() - start

    stream = BytesIO()
    start = process_time()
    index = write_frames(stream, raw, rate)
    encode_cpu = process_time() - start
    size = stream.tell()
    assert size < plain
    start = process_time()
    for second in (2, 0, 1):
        assert b"".join(index.blocks(stream, second)) == seconds[second]
    decode_cpu = process_time() - start
    print(
        f"{bits} bits: plain {plain} B in {baseline_cpu:.6f} CPU s, "
        f"shuffled {size} B in {encode_cpu:.6f} CPU s, read {decode_cpu:.6f} CPU s"
    )

    # Neither neighbouring frame is available. Seeking must not depend on decoding either.
    start_byte, end_byte = index.offsets[1:3]
    isolated = BytesIO(bytes(start_byte) + stream.getvalue()[start_byte:end_byte])
    assert b"".join(index.blocks(isolated, 1)) == seconds[1]
    isolated.truncate(end_byte - 1)
    with pytest.raises(ValueError, match="short read"):
        b"".join(index.blocks(isolated, 1))


@pytest.mark.parametrize("bits", [12, 14])
def test_export_seek_and_restore(tmp_path: Path, bits: int) -> None:
    rate = 192_003
    samples = 2 * rate + 517
    raw = adc_noise(bits, samples)
    folder = Folder(tmp_path / "original")
    folder.make()
    meta = Meta(
        "invented",
        "ci16_le",
        rate,
        100_000_000,
        samples,
        "2026-01-01T00:00:00Z",
        "invented.sigmf-data",
        synthetic=True,
    )
    data = folder.recordings / meta.file
    data.write_bytes(raw)
    write_meta(folder.recordings, meta)
    packed = archive(folder.recordings, meta, 0.01, lossless=True)
    original = folder.recordings / packed.file
    before = original.read_bytes()
    output = tmp_path / "archive.iqz"
    assert main(["export", meta.name, "--out", str(output), "--data", str(folder.root)]) == 0
    assert output.stat().st_size < len(before)
    restored = Folder(tmp_path / "restored")
    args = ["import", str(output), "--data", str(restored.root)]
    assert main(args) == 0
    kept = read_meta(meta_path(restored.recordings, meta.name))
    assert kept.samples == samples and kept.rate_hz == rate
    assert (restored.recordings / kept.file).read_bytes() == raw
    # A bad first frame cannot affect the next seek, but the whole import must fail.
    with output.open("r+b") as stream:
        stream.write(bytes(4))
        index, _ = read_index(stream)
        assert b"".join(index.blocks(stream, 1)) == raw[4 * rate : 8 * rate]
        assert b"".join(index.blocks(stream, 2)) == raw[8 * rate :]
    assert main(args) != 0
    assert not meta_path(restored.recordings, "invented-2").exists()
    assert original.read_bytes() == before and data.read_bytes() == raw


def test_frame_streaming() -> None:
    class Chunked(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            assert size and 0 < size <= 256 * 1024, "expected a bounded input read"
            return super().read(size)

    raw = adc_noise(14, 300_003)
    stream = Chunked()
    index = write_frames(stream, raw, 1_000_000_000)
    assert b"".join(index.blocks(stream, 0)) == raw


def test_known_planes_and_short_tail() -> None:
    # Eight words: bit 0 in the second, bit 15 in the seventh. One extra IQ pair stays raw.
    raw = bytes(2) + b"\x01" + bytes(10) + b"\x80" + bytes(2) + b"\xff\xff\x00\x80"
    stream = BytesIO()
    index = write_frames(stream, raw, 5)
    assert zstd.decompress(stream.getvalue()) == b"\x40" + bytes(14) + b"\x02" + raw[-4:]
    assert b"".join(index.blocks(stream, 0)) == raw
    for second in (-1, 1):
        with pytest.raises(IndexError):
            b"".join(index.blocks(stream, second))


@pytest.mark.parametrize(("size", "rate"), [(2, 1), (4, 0)])
def test_invalid_input(size: int, rate: int) -> None:
    with pytest.raises(ValueError, match="ci16_le"):
        write_frames(BytesIO(), bytes(size), rate)

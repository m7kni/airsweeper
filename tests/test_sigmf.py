"""Recordings on disk."""

from __future__ import annotations

import json
from compression import zstd
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha512
from pathlib import Path

import numpy as np
import pytest
from sigmf import sigmffile

from airsweeper.listen.recordings import find
from airsweeper.sigmf import (
    Meta,
    Reader,
    RecordingError,
    archive,
    choose_scale,
    export_pair,
    meta_path,
    read_meta,
    write_iq,
    write_meta,
)
from airsweeper.storage import Folder
from airsweeper.synth.scene import mix, write_scene

RATE = 20_000


def make(
    folder: Path, format_: str = "ci16_le", noise: float = 0.001, seconds: float = 2.5
) -> Meta:
    rng = np.random.default_rng(3)
    count = round(RATE * seconds)
    iq = (rng.standard_normal((count, 2)) @ np.array([1, 1j]) * noise).astype(np.complex64)
    meta = Meta("r", format_, RATE, 100_000_000, 0, "2026-01-01T00:00:00Z", "")
    return write_iq(folder, meta, iq)


@pytest.mark.parametrize("format_", ["ci16_le", "ci8", "cu8", "cf32_le"])
def test_archive_reads_back(tmp_path: Path, format_: str) -> None:
    meta = make(tmp_path, format_, noise=0.05)
    with Reader(tmp_path, meta) as reader:
        before = reader.read(0, meta.samples)
    packed = archive(tmp_path, meta, 0.05, lossless=True)
    path = meta_path(tmp_path, "r")
    assert read_meta(path) == packed
    # Even an unmarked import gets a digest. Never guess its hardware.
    document = json.loads(path.read_text("utf-8"))
    assert document["global"]["core:hw"] == "unknown"
    assert (
        document["global"]["core:sha512"]
        == sha512((tmp_path / packed.file).read_bytes()).hexdigest()
    )
    assert document["global"]["core:dataset"] == packed.file
    assert document["captures"][0]["core:global_index"] == 0
    sigmffile.SigMFFile(document).validate()
    assert len(packed.frames) == 3
    with Reader(tmp_path, packed) as reader:
        assert np.array_equal(reader.read(0, meta.samples), before)
        assert np.array_equal(reader.read(19_990, 30), before[19_990:20_020])


def test_sixteen_bits_become_eight_when_that_costs_nothing(tmp_path: Path) -> None:
    meta = make(tmp_path, noise=0.001)  # 33 steps of floor
    with Reader(tmp_path, meta) as reader:
        before = reader.read(0, meta.samples)
    packed = archive(tmp_path, meta, 0.001, lossless=False)
    assert packed.format == "ci8"
    with Reader(tmp_path, packed) as reader:
        error = reader.read(0, meta.samples) - before
    added = np.mean(np.abs(error) ** 2) / np.mean(np.abs(before) ** 2)
    assert 10 * np.log10(1 + added) < 0.05


def test_a_quiet_floor_or_a_strong_burst_keeps_sixteen_bits(tmp_path: Path) -> None:
    meta = make(tmp_path, noise=0.001)
    with Reader(tmp_path, meta) as reader:
        assert choose_scale(reader, 2.9 / 32768)[0] == 0
        # the true level clips nothing; a floor said to be far lower would clip everything
        assert choose_scale(reader, 0.001)[0] > 0
        assert choose_scale(reader, 0.001 / 60)[0] == 0


def test_damage_is_an_error(tmp_path: Path) -> None:
    packed = archive(tmp_path, make(tmp_path), 0.001, lossless=False)
    path = tmp_path / packed.file
    data = bytearray(path.read_bytes())
    data[packed.frames[1] + 20 : packed.frames[1] + 60] = bytes(40)
    path.write_bytes(data)
    with Reader(tmp_path, packed) as reader:
        reader.read(0, 100)
        with pytest.raises(RecordingError):
            reader.read(RATE, 100)


def test_foreign_and_hostile_metadata(tmp_path: Path) -> None:
    meta = make(tmp_path)
    path = meta_path(tmp_path, "r")
    document = json.loads(path.read_text())
    document["global"] = {
        k: v for k, v in document["global"].items() if not k.startswith("airsweeper")
    }
    path.write_text(json.dumps(document))
    assert read_meta(path).samples == meta.samples
    document["global"]["airsweeper:file"] = "../../etc/passwd"
    path.write_text(json.dumps(document))
    with pytest.raises(RecordingError):
        read_meta(path)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("samples", -1),
        ("samples", True),
        ("samples", RATE + 0.5),
        ("frames", None),
        ("frames", [0]),
        ("frames", [-1, 2, 3]),
        ("frames", [0, True, 3]),
        ("frames", [0, 2.5, 3]),
        ("frames", [0, 2, 2]),
        ("frames", [0, 3, 2]),
    ],
)
def test_archive_index_metadata(tmp_path: Path, field: str, value: object) -> None:
    iq = mix([], 100_000_000, RATE, 2.5, np.random.default_rng(7))
    original = write_scene(tmp_path, "scene", iq, 100_000_000, RATE)
    path = meta_path(tmp_path, original.name)
    document = json.loads(path.read_text())
    document["global"][f"airsweeper:{field}"] = value
    path.write_text(json.dumps(document))
    with pytest.raises(RecordingError):
        read_meta(path)


def test_archive_index_reader(tmp_path: Path) -> None:
    iq = mix([], 100_000_000, RATE, 1.5, np.random.default_rng(7))
    original = write_scene(tmp_path, "scene", iq, 100_000_000, RATE)
    packed = archive(tmp_path, original, 0.01, lossless=True)
    size = (tmp_path / packed.file).stat().st_size
    for offsets in [(0,), (0, size), (0, size + 1)]:
        with pytest.raises(RecordingError), Reader(tmp_path, replace(packed, frames=offsets)):
            pass


def test_archive_index_streamed_second(tmp_path: Path) -> None:
    iq = mix([], 100_000_000, RATE, 0.5, np.random.default_rng(7))
    original = write_scene(tmp_path, "scene", iq, 100_000_000, RATE)
    raw = (tmp_path / original.file).read_bytes()
    packed = replace(original, file="scene.sigmf-data.zst", frames=(0,))
    path = tmp_path / packed.file
    with zstd.open(path, "wb") as stream:
        stream.write(raw)
    frame = path.read_bytes()
    assert zstd.get_frame_info(frame).decompressed_size is None
    with Reader(tmp_path, packed) as reader:
        assert reader.raw(0, packed.samples).tobytes() == raw
    for delta in (-1, 1):
        changed = replace(packed, samples=packed.samples + delta)
        with Reader(tmp_path, changed) as reader, pytest.raises(RecordingError):
            reader.read(0, 1)
    for incomplete in (frame[:-1], frame + zstd.compress(b"")):
        path.write_bytes(incomplete)
        with Reader(tmp_path, packed) as reader, pytest.raises(RecordingError):
            reader.read(0, 1)


def test_export_is_a_plain_pair(tmp_path: Path) -> None:
    packed = archive(tmp_path, make(tmp_path), 0.001, lossless=False)
    with Reader(tmp_path, packed) as reader:
        out = export_pair(reader, tmp_path / "out", "x")
        expected = reader.raw(0, packed.samples)
    with Reader(tmp_path / "out", read_meta(tmp_path / "out" / "x.sigmf-meta")) as reader:
        assert np.array_equal(reader.raw(0, out.samples), expected)


def test_synthetic_archive_and_export_index_gaps_and_hash_their_own_files(tmp_path: Path) -> None:
    centre = 100_000_000
    iq = mix([], centre, RATE, 2.5, np.random.default_rng(7))
    original = write_scene(tmp_path, "invented", iq, centre, RATE)
    original_path = tmp_path / original.file
    raw = original_path.read_bytes()
    # Two losses have known positions. The rest of the lost samples cannot be timed.
    meta = replace(original, gaps=((10_000, 200), (20_000, 300)), dropped=900)
    archive(tmp_path, meta, 0.01, lossless=True)

    path = meta_path(tmp_path, meta.name)
    held = json.loads(path.read_text("utf-8"))
    sigmffile.SigMFFile(held).validate()
    assert held["global"]["core:version"] == "1.2.6"
    assert held["global"]["core:hw"] == "airsweeper software simulation (no hardware)"
    packed = read_meta(path)
    assert packed.gaps == meta.gaps
    assert packed.dropped == 900
    assert held["global"]["core:dataset"] == packed.file
    assert (
        held["global"]["core:sha512"] == sha512((tmp_path / packed.file).read_bytes()).hexdigest()
    )
    assert [(cap["core:sample_start"], cap["core:global_index"]) for cap in held["captures"]] == [
        (0, 0),
        (10_000, 10_200),
        (20_000, 20_500),
    ]

    # The listener must not double count the gaps when it sees both representations.
    start = datetime.fromisoformat(meta.start)
    cuts = find(Folder(tmp_path / "listen"), [path], [centre], None, None)
    assert [(cut.first, cut.stop, cut.start - start) for cut, _ in cuts] == [
        (0, 10_000, timedelta()),
        (10_000, 20_000, timedelta(seconds=0.51)),
        (20_000, 50_000, timedelta(seconds=1.025)),
    ]

    out = tmp_path / "out"
    with Reader(tmp_path, packed) as reader:
        exported = export_pair(reader, out, "plain")
    pair_path = meta_path(out, exported.name)
    pair = sigmffile.fromfile(str(pair_path))
    pair.validate()
    assert pair.sample_count == len(iq)
    export_meta = json.loads(pair_path.read_text("utf-8"))
    assert "core:dataset" not in export_meta["global"]
    assert export_meta["global"]["core:sha512"] == sha512(raw).hexdigest()
    assert export_meta["captures"] == held["captures"]
    assert (out / exported.file).read_bytes() == original_path.read_bytes() == raw

    # A real retune is still unsupported by the single-tune reader.
    held["captures"][1]["core:frequency"] = centre + RATE
    path.write_text(json.dumps(held), "utf-8")
    with pytest.raises(RecordingError, match="only recordings with one capture"):
        read_meta(path)


def test_a_short_file_is_refused(tmp_path: Path) -> None:
    meta = make(tmp_path)
    write_meta(tmp_path, replace(meta, samples=meta.samples + 1))
    with pytest.raises(RecordingError):
        Reader(tmp_path, read_meta(meta_path(tmp_path, "r")))

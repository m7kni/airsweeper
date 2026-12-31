"""Local archive interchange through the command line with invented samples."""

import json
import shutil
import tarfile
from dataclasses import replace
from hashlib import sha512
from pathlib import Path

import numpy as np
import pytest
from sigmf import sigmffile

from airsweeper.cli import main
from airsweeper.sigmf import Reader, archive, meta_path, read_meta, write_meta
from airsweeper.storage import Folder
from airsweeper.synth.scene import mix, write_scene


def _source(root: Path, name: str, seed: int) -> bytes:
    folder = Folder(root)
    folder.make()
    iq = mix([], 100_000_000, 20_000, 1.25, np.random.default_rng(seed))
    meta = write_scene(folder.recordings, name, iq, 100_000_000, 20_000)
    raw = (folder.recordings / meta.file).read_bytes()
    archive(folder.recordings, replace(meta, gaps=((123, 4),), dropped=4), 0.01, lossless=True)
    return raw


def test_tar_round_trip(tmp_path: Path) -> None:
    root, output, other = tmp_path / "source", tmp_path / "copy.sigmf", tmp_path / "destination"
    raw = _source(root, "first", 7)
    assert main(["export", "first", "--data", str(root), "--out", str(output)]) == 0
    with tarfile.open(output, "r:") as tar:
        assert sorted(tar.getnames()) == ["first/first.sigmf-data", "first/first.sigmf-meta"]
    sigmffile.fromfile(str(output)).validate()
    assert main(["import", str(output), "--data", str(other)]) == 0
    folder = Folder(other).recordings
    meta = read_meta(meta_path(folder, "first"))
    assert meta.gaps == ((123, 4),)
    assert (folder / meta.file).read_bytes() == raw
    assert (Folder(root).recordings / "first.sigmf-data").read_bytes() == raw
    assert main(["import", str(output), "--move", "--data", str(other)]) != 0
    assert output.exists()


@pytest.mark.parametrize("suffix", [".sigmf", ".iqz"])
def test_staging_capacity(tmp_path: Path, suffix: str, monkeypatch: pytest.MonkeyPatch) -> None:
    root, output = tmp_path / "original", tmp_path / f"copy{suffix}"
    raw = _source(root, "first", 7)
    assert main(["export", "first", "--data", str(root), "--out", str(output)]) == 0
    usage = shutil.disk_usage(tmp_path)._replace(free=len(raw) - 1)
    target = Folder(tmp_path / "copy")
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "disk_usage", lambda path: usage)
        assert main(["import", str(output), "--data", str(target.root)]) != 0
    assert not meta_path(target.recordings, "first").exists()
    assert main(["import", str(output), "--data", str(target.root)]) == 0
    assert (target.recordings / "first.sigmf-data").read_bytes() == raw


def test_archive_requires_plain_members(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, output = tmp_path / "original", tmp_path / "copy.sigmf"
    _source(root, "first", 7)
    assert main(["export", "first", "--data", str(root), "--out", str(output)]) == 0
    # Keep the real archive intact and vary just the archive reader's classification.
    monkeypatch.setattr(tarfile.TarInfo, "issparse", lambda member: member.name.endswith("-data"))
    target = Folder(tmp_path / "copy")
    assert main(["import", str(output), "--data", str(target.root)]) != 0
    assert not meta_path(target.recordings, "first").exists()


def test_collection_round_trip_and_mismatch(tmp_path: Path) -> None:
    root, other = tmp_path / "source", tmp_path / "destination"
    output = tmp_path / "copies" / "both.sigmf-collection"
    expected = {name: _source(root, name, i) for i, name in enumerate(("first", "second"))}
    args = ["export", "first", "--include", "second", "--data", str(root), "--out", str(output)]
    assert main(args) == 0
    assert main(args) != 0
    collection = sigmffile.fromfile(str(output))
    assert collection.get_stream_names() == ["first", "second"]
    collection.verify_stream_hashes()
    assert main(["import", str(output), "--data", str(other)]) == 0
    for name, raw in expected.items():
        sidecar = meta_path(Folder(other).recordings, name)
        sigmffile.fromfile(str(sidecar)).validate()
        assert sidecar.with_suffix(".sigmf-data").read_bytes() == raw
        assert json.loads(sidecar.read_text())["global"]["core:sha512"] == sha512(raw).hexdigest()
    sidecar = meta_path(output.parent, "first")
    sidecar.write_text(sidecar.read_text() + " ")
    assert main(["import", str(output), "--data", str(other)]) != 0
    data = sidecar.with_suffix(".sigmf-data")
    data.write_bytes(bytes(data.stat().st_size))
    assert main(["import", str(sidecar), "--data", str(other)]) != 0
    assert not meta_path(Folder(other).recordings, "first-2").exists()


@pytest.mark.parametrize("kind", ["ci16_be", "cf32_be", "ci32_le", "cu16_le", "ri16_le", "rf32_le"])
def test_import_sample_values(tmp_path: Path, kind: str) -> None:
    iq = mix([], 100_000_000, 20_000, 1.25, np.random.default_rng(8))
    iq = np.rint(iq.view(np.float32) * 32768).astype(np.float32) / 32768
    if kind.startswith("r"):
        iq[1::2] = 0
    words = iq[::2] if kind.startswith("r") else iq
    raw = {
        "ci16_be": (words * 32768).astype(">i2"),
        "cf32_be": words.astype(">f4"),
        "ci32_le": (words * 2**31).astype("<i4"),
        "cu16_le": (words * 32768 + 32768).astype("<u2"),
        "ri16_le": (words * 32768).astype("<i2"),
        "rf32_le": words.astype("<f4"),
    }[kind].tobytes()
    sidecar = tmp_path / "sample.sigmf-meta"
    sidecar.write_text(
        json.dumps(
            {
                "global": {"core:datatype": kind, "core:sample_rate": 20_000},
                "captures": [{"core:frequency": 100_000_000}],
            }
        )
    )
    sidecar.with_suffix(".sigmf-data").write_bytes(raw)
    dest = Folder(tmp_path / "dest")
    assert main(["import", str(sidecar), "--data", str(dest.root)]) == 0
    meta = read_meta(meta_path(dest.recordings, "sample"))
    packed = archive(dest.recordings, meta, 0.01, lossless=True)
    with Reader(dest.recordings, packed) as reader:
        assert np.array_equal(reader.read(0, meta.samples), iq.view(np.complex64))
    assert sidecar.with_suffix(".sigmf-data").read_bytes() == raw


def test_calibrated_archive_clocks_and_safe_antenna(tmp_path: Path) -> None:
    iq = mix([], 100_000_000, 20_000, 1.25, np.random.default_rng(34))
    meta = write_scene(tmp_path, "pair", iq, 100_000_000, 20_000)
    calibrated = replace(
        meta,
        synthetic=False,
        start="2026-01-01T01:00:00+01:00",
        antenna_type="dipole",
        acq_scale_factor=2.5,
        attenuation_db=6,
        gaps=((10_000, 20_000),),
    )
    packed = archive(tmp_path, calibrated, 0.01, lossless=True)
    sidecar = meta_path(tmp_path, "pair")
    assert read_meta(sidecar) == packed
    doc = json.loads(sidecar.read_text())
    sigmffile.SigMFFile(doc).validate()
    assert doc["global"]["antenna:type"] == "dipole"
    first, second = doc["captures"]
    assert first["capture_details:acq_scale_factor"] == 2.5
    assert first["capture_details:attenuation"] == 6
    assert first["capture_details:start_capture"] == "2026-01-01T00:00:00Z"
    assert second["capture_details:start_capture"] == "2026-01-01T00:00:01Z"
    assert second["capture_details:stop_capture"] == "2026-01-01T00:00:02Z"


def test_driver_only_and_metadata_only(tmp_path: Path) -> None:
    _source(tmp_path, "one", 1)
    sidecar = meta_path(Folder(tmp_path).recordings, "one")
    meta = replace(read_meta(sidecar), synthetic=False, driver="airspy")
    write_meta(
        sidecar.parent,
        meta,
        dataset_sha512=sha512((sidecar.parent / meta.file).read_bytes()).hexdigest(),
    )
    assert read_meta(sidecar).driver == "airspy"
    assert "capture_details:" not in sidecar.read_text()
    write_meta(sidecar.parent, replace(meta, driver="untrusted description", removed=True))
    document = json.loads(sidecar.read_text())
    assert "untrusted description" not in sidecar.read_text()
    assert document["global"]["core:metadata_only"] is True
    sigmffile.SigMFFile(document).validate()

"""Recovery at the handover from sweep samples to an archive, using invented noise."""

import json
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.examine import prepare
from airsweeper.sigmf import Meta, Reader, archive, meta_path, read_meta
from airsweeper.storage import Folder, adopt, remove
from airsweeper.synth.scene import mix, write_scene


def capture(folder: Folder) -> Meta:
    folder.make()
    iq = mix([], 100_000_000, 200_000, 2.25, np.random.default_rng(4))
    return write_scene(folder.recordings, "sweep", iq, 100_000_000, 200_000)


def test_archive_keeps_sidecar_fields(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    path = meta_path(folder.recordings, meta.name)
    before = json.loads(path.read_text())
    before["annotations"] = [{"core:sample_start": 13, "core:label": "test"}]
    before["global"]["example:trial"] = 5
    before["captures"][0]["example:input"] = 2
    path.write_text(json.dumps(before))
    archive(folder.recordings, meta, 0.01, lossless=False)
    after = json.loads(path.read_text())
    assert after["annotations"] == before["annotations"]
    assert after["global"]["example:trial"] == 5
    assert after["captures"][0]["example:input"] == 2


@pytest.mark.parametrize("damage", ["empty", "truncated", "changed raw", "none"])
def test_restart_after_archive_before_unlink(tmp_path: Path, damage: str) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    packed = prepare(folder.root, meta, lossless=False)
    assert packed.format == "ci8"
    raw = folder.recordings / meta.file
    data = folder.recordings / packed.file
    if damage == "empty":
        data.write_bytes(b"")
    elif damage == "truncated":
        data.write_bytes(data.read_bytes()[:-1])
    elif damage == "changed raw":
        raw.write_bytes(raw.read_bytes()[::-1])
    original, compressed = raw.read_bytes(), data.read_bytes()
    with closing(Catalogue(folder.catalogue)) as catalogue:
        problems = adopt(folder, catalogue)
        if damage == "none":
            assert not problems and not raw.exists()
            assert catalogue.count("prepared") == 1
        else:
            assert raw.exists(), "recovery discarded unchecked samples"
            assert raw.read_bytes() == original and data.read_bytes() == compressed
            assert any(raw.name in problem and data.name in problem for problem in problems)


def test_restored_samples_beside_removal_marker(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    raw = folder.recordings / meta.file
    original = raw.read_bytes()
    with closing(Catalogue(folder.catalogue)) as catalogue:
        key = catalogue.add_recording(meta, len(original))
        assert remove(folder, catalogue, key) == len(original)
        assert not raw.exists()
        raw.write_bytes(original)
        problems = adopt(folder, catalogue)
        assert raw.exists(), "a removal marker must not delete a restored file"
        assert raw.read_bytes() == original
        assert any(raw.name in problem for problem in problems)
        assert catalogue.count("removed") == 1


def test_move_stays_lossless_after_prepare(tmp_path: Path) -> None:
    source = Folder(tmp_path / "input")
    meta = capture(source)
    path = meta_path(source.recordings, meta.name)
    document = json.loads(path.read_text())
    document["global"]["example:private"] = True
    path.write_text(json.dumps(document))
    raw = source.recordings / meta.file
    original = raw.read_bytes()
    dest = Folder(tmp_path / "dest")
    dest.make()
    assert main(["import", "--move", str(path), "--data", str(dest.root)]) == 0
    assert not path.exists() and not raw.exists()
    imported = meta_path(dest.recordings, meta.name)
    packed = prepare(dest.root, read_meta(imported), lossless=False)
    assert packed.format == "ci16_le"
    assert "example:private" not in imported.read_text()
    with Reader(dest.recordings, packed) as reader:
        assert reader.raw(0, meta.samples).tobytes() == original

"""Recovery at the handover from sweep samples to an archive, using invented noise."""

import json
import os
from contextlib import closing
from hashlib import sha512
from pathlib import Path

import numpy as np
import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.config import Config, Storage
from airsweeper.examine import prepare
from airsweeper.maintain import bring_in
from airsweeper.sigmf import (
    Meta,
    Reader,
    RecordingError,
    archive,
    archive_draft,
    meta_path,
    read_meta,
)
from airsweeper.storage import GB, Folder, adopt, lacks_room, remove
from airsweeper.synth.scene import mix, write_scene


def capture(folder: Folder) -> Meta:
    folder.make()
    iq = mix([], 100_000_000, 200_000, 2.25, np.random.default_rng(4))
    return write_scene(folder.recordings, "sweep", iq, 100_000_000, 200_000)


def test_prepare_reports_work_through_each_sample_pass(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    steps: list[str] = []
    prepare(folder.root, meta, lossless=False, step=steps.append)
    for phase in ("survey", "scale", "compress", "verify"):
        assert steps.count(phase) > 1, f"no progress within {phase}"


def test_reused_draft_name_is_not_published_or_removed(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    with archive_draft(folder.recordings) as draft:
        _, path = draft
        path.unlink()
        with path.open("xb") as writer:
            with pytest.raises(RecordingError, match="temporary file"):
                prepare(folder.root, meta, lossless=True, draft=draft)
            writer.write(b"another writer")
    assert path.read_bytes() == b"another writer"
    assert not (folder.recordings / f"{meta.file}.zst").exists()
    assert (folder.recordings / meta.file).exists()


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


@pytest.mark.parametrize("move", [False, True])
@pytest.mark.parametrize("member", ["metadata", "samples", "named samples"])
def test_import_pair_paths(tmp_path: Path, member: str, move: bool) -> None:
    source = Folder(tmp_path / "input")
    meta = capture(source)
    path = meta_path(source.recordings, meta.name)
    raw = source.recordings / meta.file
    if member == "named samples":
        raw = raw.rename(raw.with_name("alternate.iq"))
        document = json.loads(path.read_text())
        document["global"]["airsweeper:file"] = raw.name
        path.write_text(json.dumps(document))
    link = path if member == "metadata" else raw
    target = link.rename(tmp_path / link.name)
    link.symlink_to(target)
    before = path.read_bytes(), raw.read_bytes()
    dest = Folder(tmp_path / "dest")
    dest.make()
    args = ["import", str(path), "--data", str(dest.root)]
    if move:
        args.append("--move")
    assert main(args) == 1
    with closing(Catalogue(dest.catalogue)) as catalogue:
        with pytest.raises(RecordingError, match="symbolic link"):
            bring_in(dest, catalogue, path, move=move)
        assert not catalogue.rows("SELECT name FROM recording")
    assert not list(dest.recordings.iterdir())
    assert link.is_symlink() and (path.read_bytes(), raw.read_bytes()) == before


def test_import_conversion_paths(tmp_path: Path) -> None:
    source = Folder(tmp_path / "input")
    meta = capture(source)
    path = meta_path(source.recordings, meta.name)
    document = json.loads(path.read_text())
    document["global"]["core:datatype"] = "cu16_le"
    target = tmp_path / path.name
    target.write_text(json.dumps(document))
    path.unlink()
    path.symlink_to(target)
    dest = Folder(tmp_path / "dest")
    dest.make()
    args = ["import", str(path), "--data", str(dest.root)]
    assert main(args) == 1
    assert not list(dest.recordings.iterdir())
    path.unlink()
    target.rename(path)
    assert main(args) == 0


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


def test_keep_raw_counts_towards_limit_and_survives_restart(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    raw = folder.recordings / meta.file
    original = raw.read_bytes()
    folder.config.write_text("[storage]\nkeep_raw = true\n")
    assert main(["analyse", "--once", "--data", str(folder.root)]) == 0
    packed = read_meta(meta_path(folder.recordings, meta.name))
    assert packed.format == "ci8" and packed.frames
    data = folder.recordings / packed.file
    data_size_before_remove = data.stat().st_size
    limit = (data_size_before_remove + len(original) / 2) / GB
    assert lacks_room(folder, Config(storage=Storage(limit_gb=limit, reserve_gb=0)))
    with closing(Catalogue(folder.catalogue)) as catalogue:
        assert adopt(folder, catalogue) == []
        assert raw.read_bytes() == original
        key = catalogue.rows("SELECT id FROM recording")[0][0]
        assert remove(folder, catalogue, key) == data_size_before_remove
        assert not data.exists() and raw.read_bytes() == original
        assert any(raw.name in problem for problem in adopt(folder, catalogue))


def test_wrong_samples_even_with_matching_compressed_hash(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    packed = prepare(folder.root, meta, lossless=False)
    raw = folder.recordings / meta.file
    data = folder.recordings / packed.file
    path = meta_path(folder.recordings, meta.name)
    document = json.loads(path.read_text())
    # A wrong scale leaves every frame readable and the compressed digest valid.
    document["global"]["airsweeper:scale"] *= 2
    path.write_text(json.dumps(document))
    assert document["global"]["core:sha512"] == sha512(data.read_bytes()).hexdigest()
    with closing(Catalogue(folder.catalogue)) as catalogue:
        assert any(raw.name in problem for problem in adopt(folder, catalogue))
    assert raw.exists() and data.exists()


def test_unowned_files_are_not_staging(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    data = folder.recordings / f"{meta.file}.zst"
    temp = data.with_suffix(".zst.tmp")
    data.write_bytes(b"unrelated")
    temp.write_bytes(b"other")
    with closing(Catalogue(folder.catalogue)) as catalogue:
        assert any(data.name in problem for problem in adopt(folder, catalogue))
    with pytest.raises(FileExistsError):
        prepare(folder.root, meta, lossless=False)
    assert data.read_bytes() == b"unrelated" and temp.read_bytes() == b"other"
    assert (folder.recordings / meta.file).exists()


def test_failed_sync_keeps_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = Folder(tmp_path)
    meta = capture(folder)
    prepare(folder.root, meta, lossless=True)
    raw = folder.recordings / meta.file
    original = raw.read_bytes()

    def fail(_: int) -> None:
        raise OSError("sync failed")

    with closing(Catalogue(folder.catalogue)) as catalogue:
        monkeypatch.setattr(os, "fsync", fail)
        assert any(raw.name in problem for problem in adopt(folder, catalogue))
    assert raw.read_bytes() == original

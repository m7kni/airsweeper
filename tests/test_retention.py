"""Only our opt-in derived copies can give way to signal clips."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.model import Certainty
from airsweeper.sigmf import archive
from airsweeper.storage import Folder
from airsweeper.synth.scene import mix, write_scene
from tests.test_catalogue import analysed, heard


def _ready(tmp_path: Path) -> Folder:
    folder = Folder(tmp_path / "source")
    folder.make()
    centre, rate = 100_000_000, 96_000
    iq = mix([], centre, rate, 1.25, np.random.default_rng(8))
    meta = write_scene(folder.recordings, "first", iq, centre, rate, start="2000-01-01T00:00:00Z")
    packed = archive(folder.recordings, replace(meta, pass_name="short"), 0.01, lossless=True)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        ident = catalogue.add_recording(packed, (folder.recordings / packed.file).stat().st_size)
        catalogue.store(
            ident,
            analysed(
                heard(centre), heard(centre + 25_000, "ax25-1200", certainty=Certainty.DECODED)
            ),
        )
    return folder


def _retain(folder: Folder, *args: str) -> int:
    return main(["retain", "--data", str(folder.root), *args])


def _source_files(folder: Folder) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.recordings.iterdir()}


def test_default_refusal_and_preview(tmp_path: Path) -> None:
    folder = _ready(tmp_path)
    original = _source_files(folder)
    assert _retain(folder, "--cache", "first") != 0
    assert _retain(folder, "--cache", "first", "--apply") != 0
    assert _retain(folder, "--cache", "first", "--dry-run") == 0
    assert not (folder.root / "derived-iq").exists()
    folder.config.write_text("[retention]\nenabled = true\n")
    assert _retain(folder, "--apply") != 0
    folder.config.write_text("[retention]\nenabled = true\nauto_pin = ['typo']\n")
    assert _retain(folder, "--apply") != 0
    assert _source_files(folder) == original


def test_apply_is_confined_to_operator_managed_copies(tmp_path: Path) -> None:
    folder = _ready(tmp_path)
    original = _source_files(folder)
    policy = "[retention]\nenabled=true\nttl_hours=1\n"
    folder.config.write_text(policy)
    assert _retain(folder, "--cache", "first", "--apply") == 0
    (cache,) = (folder.root / "derived-iq").rglob("wide.iqz")
    before = cache.read_bytes()
    ordinary = folder.root / "exports" / "wide.iqz"
    ordinary.parent.mkdir()
    ordinary.write_bytes(before)
    folder.config.write_text(policy + "[storage]\ndelete_oldest=true\n")
    assert _retain(folder, "--apply") != 0
    folder.config.write_text("[retention]\nttl_hours=1\n")
    assert _retain(folder, "--apply") != 0
    assert _retain(folder, "--dry-run") == 0
    assert cache.read_bytes() == before
    folder.config.write_text(policy)
    assert _retain(folder, "--apply") == 0
    assert not cache.exists()
    assert ordinary.read_bytes() == before
    assert _source_files(folder) == original


@pytest.mark.parametrize(
    "pin", ["pin=['first']", "auto_pin=['unknown']", "auto_pin=['decoded']", "auto_pin=['rare']"]
)
def test_pins_override_pass_expiry(tmp_path: Path, pin: str) -> None:
    folder = _ready(tmp_path)
    original = _source_files(folder)
    settings = "[retention]\nenabled=true\npass_hours=[['short',1]]\n"
    folder.config.write_text(settings + pin)
    assert _retain(folder, "--cache", "first", "--apply") == 0
    cache = folder.root / "derived-iq/2000-01-01/1/wide.iqz"
    before = cache.read_bytes()
    assert _retain(folder, "--apply") == 0
    assert cache.read_bytes() == before
    folder.config.write_text(settings.replace("short", "other"))
    assert _retain(folder, "--apply") == 0
    assert cache.read_bytes() == before
    folder.config.write_text(settings)
    assert _retain(folder, "--apply") == 0
    assert not cache.exists()
    assert (cache.parent / "clips/signals.sigmf-collection").is_file()
    assert _retain(folder, "--apply") == 0
    assert _source_files(folder) == original


@pytest.mark.parametrize("obstruction", ["changed", "clips", "link"])
def test_changed_copy_or_blocked_clips_keeps_every_file(tmp_path: Path, obstruction: str) -> None:
    folder = _ready(tmp_path)
    original = _source_files(folder)
    folder.config.write_text("[retention]\nenabled=true\nttl_hours=1\n")
    assert _retain(folder, "--cache", "first", "--apply") == 0
    cache = folder.root / "derived-iq/2000-01-01/1/wide.iqz"
    if obstruction == "changed":
        with cache.open("ab") as handle:
            handle.write(b"changed")
    elif obstruction == "clips":
        (cache.parent / "clips").mkdir()
    else:
        cache.rename(cache.with_name("saved.iqz"))
        cache.symlink_to(folder.recordings / "first.sigmf-data")
    before = cache.read_bytes()
    assert _retain(folder, "--dry-run") != 0
    assert _retain(folder, "--apply") != 0
    assert cache.read_bytes() == before
    assert _source_files(folder) == original

"""Prepared invented IQ and spectra through the viewer, directly and as a sealed clip set."""

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper.examine import prepare
from airsweeper.sigmf import Meta, write_iq
from airsweeper.synth.interference import carrier
from airsweeper.viewer.settings import Root
from tests.viewer.test_media_catalogue import CENTRE, SECRET, START, Shelf, message, shelf, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["shelf", "world"]

NAME = "invented-slice"
RATE = 48_000
FIRST = 1024
COUNT = 4096


def prepared(
    shelf: Shelf, *items: tuple, float_scale: float | None = None
) -> tuple[str, str, np.ndarray]:
    shelf.load(*items)
    folder = shelf.root / "recordings"
    iq = carrier(np.random.default_rng(27), 2) * 0.25
    meta = Meta(NAME, "ci8", RATE, CENTRE, 0, START.isoformat(), "", synthetic=True)
    if float_scale is not None:
        meta = replace(meta, format="cf32_le", scale=float_scale)
        iq[RATE - 1] = 1e-6 - 1e-6j
    prepare(shelf.root, write_iq(folder, meta, iq), lossless=True)
    rec = shelf.recording()
    shelf.world.pg.execute(
        "UPDATE radio.recording SET path=%s,rate=%s,seconds=2 WHERE uid=%s",
        (f"/invented/data/recordings/{NAME}.sigmf-data.zst", RATE, rec),
    )
    shelf.world.settings = replace(
        shelf.world.settings, roots={"clips": Root("/invented/data", shelf.root)}
    )
    [key] = [key for name, key in shelf.keys.items() if name.startswith(f"{CENTRE} ")]
    return f"/api/v1/recordings/{rec.hex}", f"/api/v1/items/{key}", iq


def test_direct_workbench_and_measure(shelf: Shelf) -> None:
    rec, item, iq = prepared(shelf, message(0, seconds=0.04))
    client = shelf.world.browser()
    assert client.get(f"{rec}/overlay-source").json()["storage"]
    spectrum = client.get(f"{rec}/spectrum").json()
    assert spectrum["source"] == "stored" and spectrum["rate_hz"] == RATE
    tile = client.get(f"{rec}/spectrum/0/mean/0/0")
    assert tile.status_code == 200, tile.text
    about = json.loads(tile.headers["signal"])
    cells = np.frombuffer(tile.content, np.uint8).reshape(about["rows"], about["columns"])
    assert about["low_hz"] + int(cells[0].argmax()) * about["bin_hz"] == CENTRE

    params = {"first": FIRST, "samples": COUNT}
    areas = client.get(
        f"{rec}/clip-areas", params={**params, "low": CENTRE - 5000, "high": CENTRE + 5000}
    ).json()
    [clip] = areas["clips"]
    initial = client.get(f"{item}/measure").json()
    assert initial["retained"]["clip"] == clip["clip"]
    selected = {**params, "clip": clip["clip"], "low": CENTRE - 5000, "high": CENTRE + 5000}
    measured = client.get(f"{item}/measure", params=selected).json()
    assert measured["image"]["source"] == "raw"
    assert measured["trace"]["first"] == FIRST and measured["trace"]["samples"] == COUNT
    assert measured["trace"]["frequency_hz"][COUNT // 2] == pytest.approx(CENTRE, abs=4)
    drawn = client.get(f"{rec}/redraw", params={**selected, "frequency": CENTRE}).json()
    assert drawn["source"] == "raw" and drawn["whole"]
    data = client.get(f"{item}/clip.sigmf-data", params={**params, "clip": clip["clip"]})
    assert data.status_code == 200
    assert data.content == np.rint(iq[:RATE].view(np.float32) * 128).astype("<i2").tobytes()
    meta = client.get(f"{item}/clip.sigmf-meta", params={**params, "clip": clip["clip"]}).json()
    assert meta["global"]["core:sha512"] == hashlib.sha512(data.content).hexdigest()
    assert NAME not in json.dumps(meta) and NAME not in data.headers["content-disposition"]

    archive = shelf.root / "recordings" / f"{NAME}.sigmf-data.zst"
    moved = archive.rename(shelf.world.folder / "invented-archive.zst")
    archive.symlink_to(moved)
    refused = client.get(f"{item}/clip.sigmf-data", params=params)
    assert refused.json()["error"]["code"] == "file_refused"


def test_direct_cut_respects_other_channels_and_clip_exclusions(shelf: Shelf) -> None:
    secret = (
        "secret",
        "calls",
        "dmr",
        SECRET,
        0.0,
        {"seconds": 0.25, "encrypted": "yes", "status": "encrypted"},
    )
    rec, item, _ = prepared(shelf, message(0, seconds=0.04), secret)
    client = shelf.world.browser()
    params = {"first": FIRST, "samples": COUNT, "frequency": CENTRE}
    assert client.get(f"{item}/measure").json()["why"][0]["code"] == "encrypted"
    assert client.get(f"{rec}/clip.sigmf-data", params=params).status_code == 403
    power = client.get(f"{rec}/redraw", params=params).json()
    assert power["source"] == "stored" and power["why"][0]["code"] == "encrypted"

    # An available original is not permission to override a published band's exclusion.
    shelf.write(
        [],
        info={"recording_uid": shelf.recording().hex.ljust(64, "0")},
        skipped=(("message", "example", CENTRE, "outside band", 1),),
    )
    assert shelf.read()
    assert client.get(f"{rec}/clips", params=params).json()["why"][0]["code"] == "excluded"


def test_command_builds_a_set_the_existing_worker_and_viewer_can_read(
    shelf: Shelf, tmp_path: Path
) -> None:
    rec, _, iq = prepared(shelf, message(0, seconds=0.04))
    out = tmp_path / "published"
    command = [
        sys.executable,
        "-m",
        "airsweeper.cli",
        "viewer",
        "build-clips",
        str(shelf.root),
        NAME,
        shelf.recording().hex,
        str(out),
        "--first",
        str(FIRST),
        "--samples",
        str(COUNT),
    ]
    subprocess.run(command, check=True, capture_output=True, timeout=20)
    duplicate = subprocess.run(command, check=False, capture_output=True, timeout=20)
    assert duplicate.returncode == 1 and b"already exists" in duplicate.stderr
    assert (shelf.root / "recordings" / f"{NAME}.sigmf-data.zst").is_file()
    shelf.root = out
    shelf.world.settings = replace(
        shelf.world.settings, roots={"clips": Root("/invented/sets", out)}
    )
    assert shelf.read()
    client = shelf.world.browser()
    params = {"first": FIRST, "samples": COUNT, "frequency": CENTRE}
    data = client.get(f"{rec}/clip.sigmf-data", params=params)
    assert data.status_code == 200, data.text
    expected = iq[FIRST : FIRST + COUNT].view(np.float32)
    assert data.content == np.rint(expected * 128).astype("<i2").tobytes()
    assert client.get(f"{rec}/spectrum/0/mean/0/0").status_code == 200

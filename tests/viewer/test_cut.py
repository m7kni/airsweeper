"""The same invented carrier through the catalogue and viewer download routes."""

import hashlib
import io
import json
import subprocess
import sys
import tarfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from starlette.testclient import TestClient

from airsweeper.catalogue import Catalogue
from airsweeper.config import Config
from airsweeper.sigmf import meta_path, read_meta, write_meta
from airsweeper.storage import Folder
from airsweeper.web import create_app
from tests.viewer.test_media_catalogue import CENTRE, SECRET, Shelf, message, shelf, world
from tests.viewer.test_survey_source import NAME, RATE, prepared

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["shelf", "world"]


def pair(content: bytes) -> tuple[dict, bytes]:
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:") as tar:
        names = tar.getnames()
        assert len(names) == 2
        data = tar.extractfile(next(n for n in names if n.endswith(".sigmf-data")))
        meta = tar.extractfile(next(n for n in names if n.endswith(".sigmf-meta")))
        assert data and meta
        return json.load(meta), data.read()


def catalogue(shelf: Shelf) -> Folder:
    folder = Folder(shelf.root)
    folder.make()
    meta = read_meta(meta_path(folder.recordings, NAME))
    db = Catalogue(folder.catalogue)
    try:
        db.add_recording(meta, (folder.recordings / meta.file).stat().st_size)
    finally:
        db.close()
    return folder


@pytest.mark.parametrize(
    ("first", "samples"), [(1200, 6000), (0, RATE * 2), (RATE, RATE), (2 * RATE - 1, 1)]
)
def test_cut_matches_catalogue(shelf: Shelf, first: int, samples: int) -> None:
    rec, _, _ = prepared(shelf, message(0, seconds=0.04))
    band = {"low": CENTRE - 3000, "high": CENTRE + 5000}
    folder = catalogue(shelf)
    with closing(Catalogue(folder.catalogue)) as db, db.transaction():
        db.db.execute(
            """INSERT INTO observation
            (recording,low_hz,high_hz,centre_hz,snr_db,peak_db,duty,bursts,type,certainty,
             disputed,examined,spans) VALUES (1,?,?,?,22,-16,0.5,2,'carrier',1,0,1,?)""",
            (CENTRE - 4000, CENTRE + 4000, CENTRE, "[[0.01,0.1],[1.2,2]]"),
        )
    old = create_app(folder, Config())
    with TestClient(old, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        response = client.get(
            "/api/cut",
            params={**band, "recording": 1, "start": first / RATE, "seconds": samples / RATE},
        )
        assert response.status_code == 200, response.text
        before, expected = pair(response.content)
    query = {**band, "frequency": CENTRE, "first": first, "samples": samples}
    sidecar = meta_path(folder.recordings, NAME)
    original = folder.recordings / read_meta(sidecar).file
    saved = original.read_bytes(), sidecar.read_bytes()
    response = shelf.world.browser().get(f"{rec}/cut.tar", params=query)
    assert response.status_code == 200, response.text
    assert (original.read_bytes(), sidecar.read_bytes()) == saved
    assert response.headers["content-type"] == "application/x-tar"
    assert response.headers["content-disposition"] == 'attachment; filename="cut.tar"'
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:") as tar:
        assert tar.getnames() == ["cut.sigmf-data", "cut.sigmf-meta"]
    after, actual = pair(response.content)
    fields = ("sample_start", "sample_count", "freq_lower_edge", "freq_upper_edge", "label")
    expected_notes = [
        {f"core:{key}": note[f"core:{key}"] for key in fields} for note in before["annotations"]
    ]
    assert expected_notes[0]["core:label"] == "Bare carrier"
    assert expected_notes[0]["core:freq_lower_edge"] == band["low"]
    assert after["annotations"] == expected_notes
    assert after == {
        "global": {
            "core:datatype": "cf32_le",
            "core:sample_rate": 12000,
            "core:version": "1.2.0",
            "core:extensions": [{"name": "airsweeper", "version": "1.0.0", "optional": True}],
            "airsweeper:usable_hz": 8000,
            "core:sha512": hashlib.sha512(actual).hexdigest(),
        },
        "captures": [
            {
                "core:frequency": CENTRE + 1000,
                "core:sample_start": 0,
                "core:datetime": before["captures"][0]["core:datetime"],
            }
        ],
        "annotations": expected_notes,
    }
    assert before["global"]["airsweeper:usable_hz"] == 8000
    assert before["global"]["core:sample_rate"] == 12000
    assert before["captures"][0]["core:frequency"] == CENTRE + 1000
    assert len(actual) == 8 * ((samples + 3) // 4)
    assert actual == expected
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:") as tar:
        metadata = tar.getmember("cut.sigmf-meta").size
    overhead = 4 * 512 + 512 * ((metadata + 511) // 512)
    assert len(response.content) == ((len(actual) + overhead + 10239) // 10240) * 10240


@pytest.mark.parametrize("width", [RATE, 8000])
def test_cut_preserves_float_archive(shelf: Shelf, tmp_path: Path, width: int) -> None:
    rec, _, iq = prepared(shelf, message(0, seconds=0.04), float_scale=1.5)
    folder = catalogue(shelf)
    first, samples = RATE * 3 // 4, RATE // 2
    low, high = CENTRE - width // 2, CENTRE + width // 2
    out = tmp_path / "cut"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "airsweeper.cli",
            "cut",
            "--data",
            str(shelf.root),
            "--out",
            str(out),
            "--low",
            str(low / 1e6),
            "--high",
            str(high / 1e6),
            "--start",
            "0.75",
            "--seconds",
            "0.5",
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    (file,) = out.glob("*.sigmf-data")
    with TestClient(
        create_app(folder, Config()), base_url="http://localhost", client=("127.0.0.1", 50000)
    ) as client:
        response = client.get(
            "/api/cut",
            params={"recording": 1, "low": low, "high": high, "start": 0.75, "seconds": 0.5},
        )
        assert response.status_code == 200, response.text
        before, expected = pair(response.content)
    assert file.read_bytes() == expected
    if width == RATE:
        assert (
            expected == (iq[first : first + samples] * np.float32(1 / 1.5)).astype("<c8").tobytes()
        )
    query = {"first": first, "samples": samples, "low": low, "high": high, "frequency": CENTRE}
    response = shelf.world.browser().get(f"{rec}/cut.tar", params=query)
    assert response.status_code == 200, response.text
    after, actual = pair(response.content)
    for key in ("core:datatype", "core:sample_rate", "airsweeper:usable_hz"):
        assert after["global"][key] == before["global"][key]
    for key in ("core:sample_start", "core:frequency", "core:datetime"):
        assert after["captures"][0][key] == before["captures"][0][key]
    assert after["annotations"] == before["annotations"] == []
    assert actual == expected
    assert after["global"]["core:sha512"] == hashlib.sha512(expected).hexdigest()


def test_cut_keeps_only_known_labels_for_the_same_visit(shelf: Shelf) -> None:
    rec, _, _ = prepared(shelf, message(0, seconds=0.04))
    folder = catalogue(shelf)
    client = shelf.world.browser()
    query = {
        "frequency": CENTRE,
        "low": CENTRE - 4000,
        "high": CENTRE + 4000,
        "first": 0,
        "samples": RATE,
    }
    with closing(Catalogue(folder.catalogue)) as db:
        with db.transaction():
            db.db.executemany(
                """INSERT INTO observation
                (recording,low_hz,high_hz,centre_hz,snr_db,peak_db,duty,bursts,type,certainty,
                 disputed,examined,spans) VALUES (1,?,?,?,22,-16,1,0,?,1,0,1,'[]')""",
                [(CENTRE - 400, CENTRE + 400, CENTRE, t) for t in ("carrier", "invented text")],
            )
        meta, _ = pair(client.get(f"{rec}/cut.tar", params=query).content)
        assert [a["core:label"] for a in meta["annotations"]] == ["Bare carrier"]
        with db.transaction():
            db.db.execute("UPDATE recording SET start='2001-01-01T00:00:00Z'")
        other, _ = pair(client.get(f"{rec}/cut.tar", params=query).content)
        assert not other["annotations"]
        assert other["captures"] == meta["captures"]


def test_cut_missing_original(shelf: Shelf) -> None:
    rec, _, _ = prepared(shelf, message(0, seconds=0.04))
    folder = shelf.root / "recordings"
    (folder / read_meta(meta_path(folder, NAME)).file).unlink()
    response = shelf.world.browser().get(
        f"{rec}/cut.tar",
        params={
            "frequency": CENTRE,
            "low": CENTRE - 1,
            "high": CENTRE + 1,
            "first": 0,
            "samples": RATE,
        },
    )
    assert response.status_code == 404
    assert "content-disposition" not in response.headers


def test_cut_refuses_another_withheld_channel(shelf: Shelf) -> None:
    secret = (
        "secret",
        "calls",
        "dmr",
        SECRET,
        0.0,
        {"seconds": 0.25, "encrypted": "yes", "status": "encrypted"},
    )
    rec, _, _ = prepared(shelf, message(0, seconds=0.04), secret)
    response = shelf.world.browser().get(
        f"{rec}/cut.tar",
        params={
            "frequency": CENTRE,
            "low": CENTRE - 500,
            "high": CENTRE + 500,
            "first": 0,
            "samples": 1200,
        },
    )
    assert response.status_code == 403 and response.json()["error"]["code"] == "encrypted"
    assert "content-disposition" not in response.headers


def test_cut_never_truncates_or_bypasses_exclusions(shelf: Shelf) -> None:
    rec, _, _ = prepared(shelf, message(0, seconds=0.04))
    client = shelf.world.browser()
    params = {
        "frequency": CENTRE,
        "low": CENTRE - 500,
        "high": CENTRE + 500,
        "first": 0,
        "samples": 2 * RATE + 1,
    }
    response = client.get(f"{rec}/cut.tar", params=params)
    assert response.status_code == 400 and response.json()["error"]["code"] == "bad_range"
    shelf.write(
        [],
        info={"recording_uid": shelf.recording().hex.ljust(64, "0")},
        skipped=(("message", "example", CENTRE, "outside band", 1),),
    )
    assert shelf.read()
    response = client.get(f"{rec}/cut.tar", params={**params, "samples": RATE})
    assert response.status_code == 403 and response.json()["error"]["code"] == "excluded"
    assert "content-disposition" not in response.headers


@pytest.mark.parametrize("samples", [12_498_881, 12_500_000])
def test_cut_counts_tar_padding_before_sending(shelf: Shelf, samples: int) -> None:
    rec, _, _ = prepared(shelf, message(0, seconds=0.04))
    folder = shelf.root / "recordings"
    meta = read_meta(meta_path(folder, NAME))
    # Repeat the invented archive. One sample beyond the last padded tar that fits.
    path = folder / meta.file
    block = path.read_bytes()
    frames = tuple(i * len(block) + offset for i in range(131) for offset in meta.frames)
    path.write_bytes(block * 131)
    write_meta(folder, replace(meta, samples=262 * RATE, frames=frames))
    shelf.world.pg.execute(
        "UPDATE radio.recording SET seconds=262 WHERE uid=%s", (shelf.recording(),)
    )
    query = {
        "frequency": CENTRE,
        "low": CENTRE - RATE // 2,
        "high": CENTRE + RATE // 2,
        "first": 0,
        "samples": samples,
    }
    response = shelf.world.browser().get(f"{rec}/cut.tar", params=query)
    assert response.status_code == 400 and response.json()["error"]["code"] == "too_much"
    assert "content-disposition" not in response.headers

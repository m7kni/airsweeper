"""Recorder archives, viewer workbench and clip exports on the same invented signal."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from airsweeper import sigmf, sigmf_bundle
from airsweeper.catalogue import Catalogue
from airsweeper.synth.interference import carrier
from airsweeper.viewer.build_clips import build
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media.survey_source import Archive
from tests.viewer.test_cut import catalogue, pair
from tests.viewer.test_media_catalogue import CENTRE, START, Shelf, message, shelf, world
from tests.viewer.test_survey_source import COUNT, NAME, RATE, prepared

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["shelf", "world"]

GAPS = ((1200, 4800), (RATE, 7200), (RATE * 2, 24000))
EXPECTED = START + timedelta(seconds=1.25)


def packed(root: Path, fmt: str, *, bad: float | None = None, **options) -> sigmf.Meta:
    folder = root / "recordings"
    iq = carrier(np.random.default_rng(27), 0.01) * 0.25
    iq[0] = 0.25 - 0.25j
    if bad is not None:
        iq[1] = bad
    meta = sigmf.Meta(NAME, fmt, RATE, CENTRE, 0, START.isoformat(), "", synthetic=True, **options)
    raw = sigmf.write_iq(folder, meta, iq)
    return sigmf.archive(folder, raw, 0.01, lossless=True)


@pytest.mark.parametrize(
    "fmt", ["ci8", "cu8", "ci16_le", "ci16_be", "cf32_le", "cf32_be", "ci32_le"]
)
def test_archive_samples(tmp_path: Path, fmt: str) -> None:
    meta = packed(tmp_path, fmt, scale=0.5)
    with sigmf.Reader(tmp_path / "recordings", meta) as reader:
        expected = reader.read(0, meta.samples)
    source = Archive.open(tmp_path, NAME, lambda: None)
    data = b"".join(source.blocks(0, meta.samples, lambda: None))
    samples = np.frombuffer(data, "<i2").astype(np.float32).view(np.complex64)
    samples /= source.scale * source.side()["global"]["airsweeper:full_scale"]
    np.testing.assert_allclose(samples, expected, rtol=0, atol=1 / 32767)


@pytest.mark.parametrize("fmt", ["cf32_le", "cf32_be"])
@pytest.mark.parametrize("bad", [np.nan, np.inf])
def test_archive_nonfinite(tmp_path: Path, fmt: str, bad: float) -> None:
    packed(tmp_path, fmt, bad=bad)
    source = Archive.open(tmp_path, NAME, lambda: None)
    with pytest.raises(Problem) as error:
        list(source.blocks(0, 2, lambda: None))
    assert error.value.body["error"]["code"] == "bad_format"


@pytest.mark.parametrize("origin", [None, 1234])
def test_archive_index(tmp_path: Path, origin: int | None) -> None:
    packed(tmp_path, "ci8", gaps=((0, 5), (20, 10), (90, 11)), global_index=origin)
    source = Archive.open(tmp_path, NAME, lambda: None)
    assert source.continuous(20, 90) and not source.continuous(19, 90)


@pytest.mark.parametrize(
    "field,value", [("global_index", 31), ("frequency", CENTRE + 1), ("sample_start", 20.0)]
)
def test_archive_inconsistent_index(tmp_path: Path, field: str, value: float) -> None:
    packed(tmp_path, "ci8", gaps=((20, 10),))
    path = sigmf.meta_path(tmp_path / "recordings", NAME)
    side = json.loads(path.read_bytes())
    side["captures"][1][f"core:{field}"] = value
    path.write_text(json.dumps(side))
    with pytest.raises(Problem) as error:
        Archive.open(tmp_path, NAME, lambda: None)
    assert error.value.status == 500 and error.value.body["error"]["code"] == "bad_format"


@pytest.mark.parametrize("indexed", [False, True])
def test_archive_workbench_clock(shelf: Shelf, indexed: bool) -> None:
    rec, _, _ = prepared(shelf, message(1, seconds=0.04))
    folder = shelf.root / "recordings"
    meta = replace(sigmf.read_meta(sigmf.meta_path(folder, NAME)), gaps=GAPS)
    # Legacy sidecars keep just one capture, isolating clock errors from index parsing.
    digest = sigmf.file_sha512(folder / meta.file) if indexed else None
    sigmf.write_meta(folder, meta, dataset_sha512=digest)
    client = shelf.world.browser()
    query = {"first": RATE, "samples": COUNT, "frequency": CENTRE}
    response = client.get(f"{rec}/clip.sigmf-meta", params=query)
    assert response.status_code == 200, response.text
    assert datetime.fromisoformat(response.json()["captures"][0]["core:datetime"]) == EXPECTED
    band = {**query, "low": CENTRE - 3000, "high": CENTRE + 3000}
    redraw = client.get(f"{rec}/redraw", params=band)
    assert redraw.status_code == 200 and redraw.json()["source"] == "raw"
    clip = client.get(f"{rec}/clips", params=query).json()["clips"][0]
    cut = client.get(f"{rec}/cut.tar", params={**band, "clip": clip["clip"], "first": RATE + 480})
    assert cut.status_code == 200, cut.text
    side, _ = pair(cut.content)
    assert datetime.fromisoformat(side["captures"][0]["core:datetime"]) == EXPECTED + timedelta(
        milliseconds=10
    )


def test_archive_build_clock(shelf: Shelf, tmp_path: Path) -> None:
    prepared(shelf, message(1, seconds=0.04))
    folder = catalogue(shelf)
    meta = replace(sigmf.read_meta(sigmf.meta_path(folder.recordings, NAME)), gaps=GAPS)
    sigmf.write_meta(folder.recordings, meta)
    with closing(Catalogue(folder.catalogue)) as db, db.transaction():
        db.db.execute("UPDATE recording SET state='done'")
        db.db.execute(
            """INSERT INTO observation
            (recording,low_hz,high_hz,centre_hz,snr_db,peak_db,duty,bursts,type,certainty,
             disputed,examined,spans) VALUES (1,?,?,?,22,-16,0.5,2,'carrier',1,0,1,'[[1.125,1.2]]')""",
            (CENTRE - 4000, CENTRE + 4000, CENTRE),
        )
        sigmf_bundle.export(folder, db, [NAME], tmp_path / "bundle.sigmf-collection", clips=True)
    [reference] = tmp_path.glob("*.sigmf-meta")
    assert datetime.fromisoformat(sigmf.read_meta(reference).start) == EXPECTED
    out = tmp_path / "sealed"
    with pytest.raises(ValueError, match="uninterrupted"):
        build(shelf.root, NAME, shelf.recording(), out, RATE - 1, COUNT)
    sealed = build(shelf.root, NAME, shelf.recording(), out, RATE, COUNT)
    [path] = (sealed / "clips").glob("*.sigmf-meta")
    assert (
        datetime.fromisoformat(json.loads(path.read_bytes())["captures"][0]["core:datetime"])
        == EXPECTED
    )

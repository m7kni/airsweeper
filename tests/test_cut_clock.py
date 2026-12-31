"""Recording-clock times and loss markers on exported synthetic IQ."""

import io
import json
import tarfile
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from starlette.testclient import TestClient

from airsweeper import sigmf
from airsweeper.catalogue import Catalogue
from airsweeper.channel import Channel
from airsweeper.cli import main
from airsweeper.config import Config
from airsweeper.harvest import events, slices
from airsweeper.model import Span
from airsweeper.storage import Folder
from airsweeper.synth.scene import write_scene
from airsweeper.viewer.media.survey_source import Archive
from airsweeper.web import create_app, plates
from tests.test_catalogue import analysed, heard

RATE = 72_000
HZ = 100_000_000
# The last gap is exactly at the end of the cut windows.
GAPS = ((RATE, RATE), (154_800, 36_000), (180_000, RATE))


def recording(root: Path, gaps: tuple[tuple[int, int], ...] = GAPS) -> tuple[Folder, sigmf.Meta]:
    folder = Folder(root)
    folder.make()
    iq = np.zeros(3 * RATE, dtype=np.complex64)
    iq[162_000] = 0.5  # Place the loudest window after the second gap.
    meta = write_scene(folder.recordings, "clock", iq, HZ, RATE, start="2026-01-01T00:00:00Z")
    meta = replace(meta, gaps=gaps, dropped=sum(count for _, count in gaps))
    sigmf.write_meta(folder.recordings, meta)
    return folder, meta


def test_cut_clock_cli(tmp_path: Path) -> None:
    folder, _ = recording(tmp_path / "source")
    out = tmp_path / "cut"
    assert (
        main(
            [
                "cut",
                "--data",
                str(folder.root),
                "--low",
                "99.964",
                "--high",
                "100.036",
                "--out",
                str(out),
                "--start",
                "2",
                "--seconds",
                "0.5",
            ]
        )
        == 0
    )
    (path,) = out.glob("*.sigmf-meta")
    made = sigmf.read_meta(path)
    assert made.start == "2026-01-01T00:00:03.000Z"
    assert made.gaps == ((10_800, 36_000),)
    assert sigmf.known_loss(made) == 36_000


def test_cut_clock_web_at_gap(tmp_path: Path) -> None:
    folder, meta = recording(tmp_path)
    with closing(Catalogue(folder.catalogue)) as db:
        ident = db.add_recording(meta, 0)
    with TestClient(
        create_app(folder, Config()), base_url="http://localhost", client=("127.0.0.1", 50_000)
    ) as browser:
        result = browser.get(
            "/api/cut",
            params={
                "recording": ident,
                "low": HZ - RATE // 2,
                "high": HZ + RATE // 2,
                "start": 2.15,
                "seconds": 0.35,
            },
        )
    assert result.status_code == 200, result.text
    with tarfile.open(fileobj=io.BytesIO(result.content)) as tar:
        (name,) = (name for name in tar.getnames() if name.endswith(".sigmf-meta"))
        handle = tar.extractfile(name)
        assert handle is not None
        doc = json.load(handle)
    assert doc["captures"][0]["core:datetime"] == "2026-01-01T00:00:03.650Z"
    assert "airsweeper:gaps" not in doc["global"]
    assert doc["global"]["airsweeper:dropped"] == 0


def test_cut_clock_decimated_gap_markers(tmp_path: Path) -> None:
    folder, _ = recording(tmp_path / "source", ((144_001, 2), (144_006, 2), (144_007, 8)))
    out = tmp_path / "packed" / "recordings"
    assert (
        main(
            [
                "cut",
                "--data",
                str(folder.root),
                "--low",
                "99.991",
                "--high",
                "100.009",
                "--out",
                str(out),
                "--start",
                "2",
                "--seconds",
                "0.5",
            ]
        )
        == 0
    )
    (path,) = out.glob("*.sigmf-meta")
    made = sigmf.read_meta(path)
    assert made.rate_hz == 24_000
    assert sigmf.known_loss(made) == made.dropped == 4
    assert made.gaps == ((1, 1), (2, 3))
    sigmf.archive(out, made, 0.01, lossless=True)
    archived = Archive.open(out.parent, made.name, lambda: None)
    # Decimating must not turn the in-window loss into loss before the first sample.
    assert archived.utc_at(0).isoformat() == "2026-01-01T00:00:02+00:00"
    assert archived.gaps == made.gaps


def test_cut_clock_bundle(tmp_path: Path) -> None:
    folder, meta = recording(tmp_path / "source")
    seen = heard(HZ)
    seen = replace(seen, candidate=replace(seen.candidate, spans=(Span(2.125, 2.375),)))
    with closing(Catalogue(folder.catalogue)) as db:
        db.store(db.add_recording(meta, 0), analysed(seen))
    out = tmp_path / "export" / "clock.sigmf-collection"
    assert (
        main(["export", meta.name, "--clips", "--data", str(folder.root), "--out", str(out)]) == 0
    )
    (path,) = out.parent.glob("*.sigmf-meta")
    assert sigmf.read_meta(path).start == "2026-01-01T00:00:03.000Z"


def test_cut_clock_plate_and_burst(tmp_path: Path) -> None:
    folder, meta = recording(tmp_path)
    details: dict = {}
    files = plates.render(
        sigmf.meta_path(folder.recordings, meta.name),
        HZ,
        10_000,
        2.0,
        details,
        sound=False,
        am=False,
    )
    window = json.loads(files["iqmeta"][1])["captures"][0]["core:datetime"]
    assert window == "2026-01-01T00:00:02.950000+00:00"
    assert details["rate"] == 24_000
    # The five decimal places in the preview offset still locate a unique 24 kHz sample.
    peak = round(details["offset"] * 24_000)
    assert 1.95 + peak / 24_000 > 2.15
    burst = json.loads(files["clipmeta"][1])["captures"][0]["core:datetime"]
    assert datetime.fromisoformat(burst) == datetime.fromisoformat(
        "2026-01-01T00:00:03.450000+00:00"
    ) + timedelta(seconds=peak / 24_000)


def test_cut_clock_harvest_slice_at_gap(tmp_path: Path) -> None:
    folder, meta = recording(tmp_path / "source")
    span = Span(2.15, 2.4)
    candidate = heard(HZ).candidate
    with sigmf.Reader(folder.recordings, meta) as reader:
        channel = Channel(candidate, RATE, reader.read(154_800, 18_000), (span,), 1)
    packed = events.pack(tmp_path, meta, channel, slices.quantise(channel), 1_000_000)
    kept = sigmf.read_meta(sigmf.meta_path(tmp_path / "intervals", packed["name"]))
    assert kept.start == "2026-01-01T00:00:03.650000+00:00"
    np.testing.assert_array_equal(slices.load(tmp_path, packed), channel.iq)

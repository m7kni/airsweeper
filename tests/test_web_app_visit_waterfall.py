"""Drive the signal page with two visits from generated recordings and the real API."""

from __future__ import annotations

import json
import subprocess
from contextlib import closing
from pathlib import Path

import numpy as np
from starlette.testclient import TestClient

from airsweeper.catalogue import Analysis, Catalogue, Observed
from airsweeper.config import Config
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.naming import Named
from airsweeper.sigmf import Reader
from airsweeper.storage import Folder, survey_path
from airsweeper.survey import make_survey
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.web import create_app

HZ = 200_000_000


def make_visit_recordings(root: Path) -> Folder:
    """Make an openable fixture with two surveys and fixed observation edges."""
    folder = Folder(root)
    folder.make()
    carrier = generators()["carrier"]
    rate = 128_000
    with closing(Catalogue(folder.catalogue)) as db:
        for visit, (name, hz, half, snr, seconds) in enumerate(
            (("strong-visit", HZ, 1200, 30, 2.0), ("weak-visit", HZ + 900, 1700, 15, 3.0)), 1
        ):
            start = f"2000-01-0{visit}T12:00:00Z"
            iq = mix([Placement(carrier, hz, snr)], HZ, rate, seconds, np.random.default_rng(visit))
            meta = write_scene(folder.recordings, name, iq, HZ, rate, start=start)
            with Reader(folder.recordings, meta) as reader:
                make_survey(reader, burst_map=False).save(survey_path(root, name))
            candidate = Candidate(0, hz - half, hz + half, hz, snr, snr, 1, (Span(0, seconds),))
            heard = Observed(candidate, Named("carrier", Certainty.MEASURED), None, (), True)
            db.store(db.add_recording(meta, 0), Analysis("fixture", 1, 1, -90, 0, 0, (), (heard,)))
    return folder


def test_web_app_visit_waterfall(tmp_path: Path) -> None:
    folder = make_visit_recordings(tmp_path)
    with TestClient(create_app(folder, Config()), base_url="http://localhost") as client:
        paths = {
            "status": "status",
            "recordings": "recordings",
            "signals/1": "signals/1",
            "waterfall/1": "waterfall/1?low=199986800&high=200013200",
            "waterfall/2": "waterfall/2?low=199987200&high=200014600",
        }
        fixture = {}
        for name, path in paths.items():
            answer = client.get(f"/api/{path}")
            assert answer.status_code == 200
            fixture[name] = answer.json()
    assert [o["recording_name"] for o in fixture["signals/1"]["observations"]] == [
        "weak-visit",
        "strong-visit",
    ]
    result = subprocess.run(
        ["node", Path(__file__).with_name("web_app_visit_waterfall.mjs")],
        input=json.dumps(fixture),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

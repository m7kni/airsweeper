"""Generated visits and marker-only calls for the recording-to-search boundary."""

from contextlib import closing
from pathlib import Path

import numpy as np
from starlette.testclient import TestClient

from airsweeper import listen_store
from airsweeper.catalogue import Analysis, Catalogue, Observed
from airsweeper.config import Config, Web
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.naming import Named
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.web import create_app

CENTRE = 200_000_000
START = "2000-01-01T23:59:59.912345Z"
END = "2000-01-02T00:00:00.037345Z"
LAST = "2000-01-02T00:00:00.037344Z"
RECENT = "2000-01-02T00:00:01.111111Z"
SIGNAL = "/api/signals/1"
SEARCH = "/api/conversations"
LOCAL = "http://localhost"
BOUNDS = {"from": START, "to": END, "low": "199999000", "high": "200001000"}
STORE = "calls/source.db"


def make_recording_calls(root: Path) -> Folder:
    """Make two synthetic visits and a private, disposable SQLite store of marker calls."""
    folder = Folder(root)
    folder.make()
    carrier = generators()["carrier"]
    rate = 128_000
    with closing(Catalogue(folder.catalogue)) as db:
        for visit, (name, start, seconds, snr, half) in enumerate(
            (("second-visit", START, 0.125, 20, 1000), ("first-visit", RECENT, 0.25, 30, 1400)),
            1,
        ):
            iq = mix(
                [Placement(carrier, CENTRE, snr)],
                CENTRE,
                rate,
                seconds,
                np.random.default_rng(visit),
            )
            meta = write_scene(folder.recordings, name, iq, CENTRE, rate, start=start)
            candidate = Candidate(
                0, CENTRE - half, CENTRE + half, CENTRE, snr, snr, 1, (Span(0, seconds),)
            )
            heard = Observed(candidate, Named("carrier", Certainty.MEASURED), None, (), True)
            db.store(db.add_recording(meta, 0), Analysis("fixture", 1, 1, -90, 0, 0, (), (heard,)))
        # Supply fractional edges to the reader so rounding to nearest would lose both edge calls.
        with db.db:
            db.db.execute(
                "UPDATE observation SET low_hz=low_hz+0.75, high_hz=high_hz-0.75 WHERE recording=1"
            )

    source = root / STORE
    source.parent.mkdir(mode=0o700)
    calls = [
        (START, 199_999_000),
        (LAST, 200_001_000),
        *(("2000-01-02T00:00:00.001000Z", CENTRE + i) for i in range(11)),
        ("2000-01-01T23:59:59.912344Z", CENTRE),
        (END, CENTRE),
        ("2000-01-02T00:00:00.000000Z", 199_998_999),
        ("2000-01-02T00:00:00.000000Z", 200_001_001),
        (RECENT, 200_001_300),
    ]
    with listen_store.run(source, {}) as (db, run):
        listen_store.write(
            db,
            run,
            source.parent,
            [
                (
                    "calls",
                    {
                        "mode": "am",
                        "frequency_hz": hz,
                        "utc": utc,
                        "seconds": 1,
                        "recording": "independent-marker",
                        "source": f"EX-{number}",  # or they are one call at several tunings
                    },
                )
                for number, (utc, hz) in enumerate(calls)
            ],
        )
    return folder


def test_recording_call_search_boundary(tmp_path: Path) -> None:
    folder = make_recording_calls(tmp_path)
    with TestClient(create_app(folder, Config()), base_url=LOCAL) as public:
        assert public.get(SEARCH, params=BOUNDS).status_code == 404
        response = public.get(SIGNAL)
        assert response.status_code == 200
        assert "independent-marker" not in response.text
        signal = response.json()
        assert sorted((r["start"], r["seconds"]) for r in signal["observations"]) == [
            (START, 0.125),
            (RECENT, 0.25),
        ]
    for web in (Web(conversation_database=STORE), Web(conversation_dsn_file="not-opened")):
        with TestClient(create_app(folder, Config(web=web)), base_url=LOCAL) as client:
            assert client.get(SIGNAL).json() == signal
            status = client.get("/api/status").json()
            assert status["conversation_search"] is False and not status.get("messages")
            assert client.get(SEARCH, params=BOUNDS).status_code == 404

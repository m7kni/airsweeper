"""A completed pass carries its measured peaks into either search copy without the files."""

from __future__ import annotations

import hashlib
import subprocess
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pytest

from airsweeper import cli, listen, listen_conversations, listen_search, listen_store
from airsweeper.harvest import leases, replica
from airsweeper.synth import analogue
from tests.viewer import data

pytest_plugins = ["tests.test_listen_search"]


def _save(path: Path, folder: Path) -> list[tuple[str, float | None]]:
    made = data.Recording("peaks", "EX-Test", data.CLOCK_CHANGE, data.TRUNKED)
    tone = analogue.access_tone(np.random.default_rng(1), analogue.RATE, "ctcss")[::6]
    raw = folder / "tone.wav"
    for i, amplitude in enumerate((40, 400)):
        with wave.open(str(raw), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes((tone * amplitude).astype("<i2").tobytes())
        name = listen._encode(
            folder,
            listen.Call(raw, 0, 1, encrypted=False),
            made.start,
            made.centre,
            "dmr",
            "mp3",
            i,
        )
        made.add("calls", "dmr", 30 * i, seconds=1, file=name, status="audio", encrypted=False)
    # A non-audio marker fails decoding if any ineligible call is measured.
    (folder / "marker.mp3").write_bytes(b"not audio")
    for n, policy in enumerate(
        (
            {"encrypted": True},
            {"encrypted": None},
            {"encrypted": False, "metadata_only": True},
            {"encrypted": False, "protected": True},
            {"encrypted": False, "decoded": {"protected": True}},
        ),
        start=2,
    ):
        made.add(
            "calls",
            "dmr",
            30 * n,
            0,
            seconds=1,
            file=name if policy["encrypted"] is None else "marker.mp3",
            status="audio",
            **policy,
        )
    made.add("calls", "dmr", 210, seconds=1, status="audio", encrypted=False, file="missing.mp3")
    with listen_store.run(path, {}, program="harvest") as (db, run):

        def replace(rows, generation):
            listen_store.replace(
                db,
                run,
                folder,
                rows,
                made.source,
                frequency_hz=made.centre,
                decoder="example-dmr",
                generation=generation,
            )

        replace(made.rows, 1)
        # The same invalid marker must fail an eligible replacement and leave prior results intact.
        with pytest.raises(subprocess.CalledProcessError):
            replace([("calls", {**made.rows[0][1], "file": "marker.mp3"})], 2)
        saved = [
            (key, peak)
            for key, peak in db.execute(
                "SELECT event_key,fields->>'audio_peak_dbfs' FROM calls ORDER BY utc"
            )
        ]
        peaks = [peak for _, peak in saved]
        assert peaks[0] is not None and peaks[0] < -50 < peaks[1], peaks
        assert peaks[2] is None and peaks[3] == peaks[1]
        assert peaks[4:] == [None] * 4
        return saved


@pytest.mark.parametrize("dedicated", [False, True])
def test_saved_call_peaks(postgres, tmp_path: Path, dedicated: bool) -> None:
    pg, dsn = postgres
    path = tmp_path / "results.db"
    with TemporaryDirectory(dir=tmp_path) as folder:
        saved = _save(path, Path(folder))
    # No audio remains. Load the same result twice, including the sealed-bundle route.
    if dedicated:
        pg.execute(leases.SCHEMA, prepare=False)
        replica.initialise(pg)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    for _ in range(2):
        if dedicated:
            listen_search.sync(pg, path, owner=digest, part="events", digest=digest)
        else:
            assert (
                cli.main(["listen", "sync", "--dsn-file", str(dsn), "--database", str(path)]) == 0
            )
        pg.execute("SET search_path=radio,public")
        with pg.transaction():
            listen_conversations.rebuild(pg, replica=True)
        loaded = pg.execute("""SELECT e.event_key,(e.fields->>'audio_peak_dbfs')::float8
            FROM event e JOIN call c ON c.event_id=e.id ORDER BY e.t""").fetchall()
        assert loaded == saved

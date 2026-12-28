"""Offline acceptance identifies exactly which older results may be loaded."""

import json
import sqlite3
from contextlib import closing

import pytest

from airsweeper import cli, listen_store
from airsweeper.harvest import leases
from tests.viewer.test_harvest_acceptance import arguments, export
from tests.viewer.test_harvest_legacy import digest, snapshot

pytest_plugins = ["tests.test_listen_search"]


def _calls(path, *, modern=False):
    with closing(sqlite3.connect(path)) as db, db:
        if modern:
            listen_store.require_observations(db, initialise=True)
        db.execute("""INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,
                status,seconds,encrypted,mp3,fields)
            SELECT substr(uid,1,63)||'a',1,r.id,r.start,200000000,'example','ok',0.25,
                r.id=3,CASE WHEN r.id<>3 THEN 'placeholder' END,'{}'
            FROM recordings r JOIN recording_identity i ON i.recording=r.id""")


def _seal(manifest):
    body = json.loads(manifest.read_text())
    body["files"]["harvest.db"] = digest(manifest.parent / "harvest.db")
    manifest.write_text(json.dumps(body))
    return digest(manifest)


def _export(root, dsn, modern):
    settings, store, manifest, records = export(root, dsn)
    _calls(store)
    records[2]["digest"] = records[3]["digest"] = digest(store)
    _calls(manifest.parent / "harvest.db", modern=modern)
    records[1]["digest"] = _seal(manifest)
    return settings, store, manifest, records


@pytest.mark.parametrize("modern", [False, True])
def test_historical_report(postgres, tmp_path, capsys, modern):
    pg, dsn = postgres
    settings, store, _, records = _export(tmp_path, dsn, modern)
    args = arguments(tmp_path / "receipt", records, store)
    for _ in range(2):
        assert cli.main(["cluster", settings, *args]) == 0
        assert json.loads(capsys.readouterr().out)["historical_calls"] == (2 if modern else 3)
        assert leases.counts(pg, records[0]["plan"]) == {"done": 3, "loaded": 0}


@pytest.mark.parametrize("modern", [False, True])
def test_historical_load(postgres, tmp_path, capsys, modern):
    pg, dsn = postgres
    settings, store, _, records = _export(tmp_path, dsn, modern)
    before = snapshot(tmp_path / "results")

    def run(*args):
        assert cli.main(["cluster", settings, *args, "--legacy", str(store)]) == 0
        return capsys.readouterr().out

    install = arguments(tmp_path / "receipt", records)
    for pending in (3, 0):
        run(*install)
        assert f"loaded {pending} failed 0" in run("load")
        report = run("finalise")
        assert "calls 3 messages 0 signals 3" in report
        assert f"historical calls {2 if modern else 3}" in report
        reason = "accepted_without_observations"
        assert pg.execute("""SELECT e.encrypted,c.mp3,c.observed_encrypted,c.observed_available,
                c.historical_reason FROM radio.call c JOIN radio.event e ON e.id=c.event_id
                ORDER BY e.t""").fetchall() == [
            (True, None, None, None, reason),
            (False, "placeholder", None, None, reason),
            (False, "placeholder", False, True, None)
            if modern
            else (False, "placeholder", None, None, reason),
        ]
    assert snapshot(tmp_path / "results") == before


def test_ordinary_seed_requires_observations(postgres, tmp_path, capsys):
    pg, dsn = postgres
    settings, store, _, records = _export(tmp_path, dsn, False)
    plan, entries = leases.read_plan(tmp_path / "plan", "old")
    row = records[2]
    leases.seed(pg, plan, entries, {2: (row["digest"], row["legacy_id"])})
    assert cli.main(["cluster", settings, "load", "--legacy", str(store)]) == 0
    assert "loaded 0 failed 1" in capsys.readouterr().out
    assert leases.counts(pg, plan)["loaded"] == 0
    assert not pg.execute("SELECT 1 FROM radio.call").fetchone()


@pytest.mark.parametrize("partial", [False, True])
def test_historical_replacement(postgres, tmp_path, capsys, partial):
    pg, dsn = postgres
    settings, store, manifest, records = _export(tmp_path, dsn, partial)
    if partial:
        with closing(sqlite3.connect(manifest.parent / "harvest.db")) as db, db:
            db.execute("DELETE FROM call_observations")
        records[1]["digest"] = _seal(manifest)
    assert cli.main(["cluster", settings, *arguments(tmp_path / "receipt", records, store)]) == 0
    if not partial:
        with closing(sqlite3.connect(manifest.parent / "harvest.db")) as db, db:
            db.execute("UPDATE calls SET seconds=0.5")
        pg.execute("UPDATE radio.harvest_job SET digest=%s WHERE ordinal=5", (_seal(manifest),))
    assert cli.main(["cluster", settings, "load", "--legacy", str(store)]) == 0
    assert "loaded 2 failed 1" in capsys.readouterr().out
    assert pg.execute("""SELECT ordinal,loaded IS NOT NULL,load_error IS NOT NULL
        FROM radio.harvest_job ORDER BY ordinal""").fetchall() == [
        (2, True, False),
        (4, True, False),
        (5, False, True),
    ]

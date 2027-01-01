"""Offline acceptance identifies exactly which older results may be loaded."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from airsweeper import cli, listen_store
from airsweeper.harvest import cluster, leases, mark_copies
from tests.viewer.test_harvest_acceptance import arguments, export
from tests.viewer.test_harvest_legacy import capture, digest, queue, result, snapshot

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


def _paired_export(tmp_path, dsn):
    settings, store, manifest, records = export(tmp_path, dsn)
    with closing(sqlite3.connect(manifest.parent / "harvest.db")) as db, db:
        for i, flag in enumerate((True, False, False, None)):
            fields = {
                "source": "11",
                "destination": "22",
                "time_basis": "onset",
                "colour": 5,
                "encrypted": flag,
            }
            if i == 2:
                fields["privacy_evidence"] = "embedded LC"
            db.execute(
                """INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,
                    status,slot,seconds,source,destination,encrypted,mp3,fields)
                SELECT ?,1,id,start,?,'dmr',?,1,1,'11','22',?,?,? FROM recordings""",
                (
                    f"{i + 1:02x}" * 32,
                    200000000 + i // 2 * 25000 + i % 2 * 400,
                    "encrypted-skip" if flag else "ok",
                    int(bool(flag)),
                    None if flag else "placeholder",
                    json.dumps(fields),
                ),
            )
    records[1]["digest"] = _seal(manifest)
    cluster.command([settings, *arguments(tmp_path / "receipt", records, store)])
    return [settings, "load", "--legacy", str(store)]


def test_offline_copy_decisions(postgres, tmp_path, capsys):
    pg, dsn = postgres
    load = _paired_export(tmp_path, dsn)
    for changes in (1, 0):
        cluster.command(load)
        output = capsys.readouterr().out
        assert pg.execute("SELECT count(*) FROM radio.call").fetchone() == (4,)
        assert not mark_copies.correct(pg), "pending copy decisions after load"
        assert not mark_copies.correct(pg, clear=True), "pending copy confirmations after load"
        assert f"copies marked {changes} confirmed {changes}" in output
        # Marking a clear copy changes publication, not its verified audio reference.
        assert pg.execute("""SELECT e.encrypted,c.mp3 IS NOT NULL
            FROM radio.event e JOIN radio.call c ON c.event_id=e.id
            ORDER BY e.freq_hz""").fetchall() == [
            (True, False),
            (True, True),
            (False, True),
            (False, True),
        ]
        cluster.command([load[0], "finalise", *load[2:]])


@pytest.mark.parametrize("pending", [False, True])
def test_offline_copy_verification(postgres, tmp_path, monkeypatch, pending):
    pg, dsn = postgres
    load = _paired_export(tmp_path, dsn)
    correct = mark_copies.correct
    steps = []

    def inspect(conn, *, apply=False, clear=False):
        if not steps:
            # A second connection, as used by the viewer and audio consumers.
            assert pg.execute("SELECT count(*) FROM radio.call").fetchone() == (0,)
        steps.append((apply, clear))
        result = correct(conn, apply=apply, clear=clear)
        return {"pending": [1]} if not apply and clear == pending else result

    with monkeypatch.context() as patch:
        patch.setattr(mark_copies, "correct", inspect)
        with pytest.raises(leases.PlanError, match="copy"):
            cluster.command(load)
    assert steps[:2] == [(True, False), (True, True)]
    assert (False, pending) in steps
    assert pg.execute("SELECT count(*) FROM radio.call").fetchone() == (0,)
    assert pg.execute("SELECT count(loaded) FROM radio.harvest_job").fetchone() == (0,)
    cluster.command(load)
    assert pg.execute("SELECT count(*) FROM radio.call").fetchone() == (4,)

    def outstanding(conn, *, clear):
        return {"pending": [1]} if clear == pending else {}

    with monkeypatch.context() as patch:
        patch.setattr(mark_copies, "correct", outstanding)
        with pytest.raises(leases.PlanError, match="copy"):
            cluster.command([load[0], "finalise", *load[2:]])


def test_second_plan_after_an_ordinary_load(postgres, tmp_path):
    pg, dsn = postgres
    first = tmp_path / "first"
    entry = capture(first, 6)
    cfg, plan, settings = queue(first, dsn, [entry])
    cluster.command([settings, "seed"])
    leases.control(pg, plan, "", "resume")
    lease = leases.claim(pg, plan, cfg, [])
    assert lease is not None
    folder = first / "results" / plan / "1" / str(lease.attempt)
    manifest = result(folder, "indexed", [(6, entry)])
    _calls(folder / "harvest.db", modern=True)
    assert leases.finish(pg, plan, "test", 1, lease.attempt, digest=_seal(manifest))
    cluster.command([settings, "load"])
    cluster.command([settings, "finalise"])

    def original():
        return pg.execute("""SELECT e.event_key,c.status,c.mp3,c.observed_available
            FROM radio.call c JOIN radio.event e ON e.id=c.event_id
            WHERE c.historical_reason IS NULL ORDER BY e.event_key""").fetchall()

    before = original()
    assert len(before) == 1
    load = _paired_export(tmp_path / "second", dsn)
    for _ in range(2):
        cluster.command(load)
        cluster.command([load[0], "finalise", *load[2:]])
        assert leases.counts(pg, plan) == {"done": 1, "loaded": 1}
        assert original() == before
        assert pg.execute("SELECT count(*) FROM radio.call").fetchone() == (5,)
        assert not mark_copies.correct(pg)
        assert not mark_copies.correct(pg, clear=True)


def test_loader_without_web(postgres, tmp_path):
    pg, dsn = postgres
    entry = capture(tmp_path, 1)
    cfg, plan, settings = queue(tmp_path, dsn, [entry])
    cluster.command([settings, "seed"])
    leases.control(pg, plan, "", "resume")
    lease = leases.claim(pg, plan, cfg, [])
    assert lease is not None
    folder = Path(cfg["results"]) / plan / "1" / str(lease.attempt)
    manifest = result(folder, "indexed", [(1, entry)])
    _calls(folder / "harvest.db", modern=True)
    assert leases.finish(pg, plan, "test", 1, lease.attempt, digest=_seal(manifest))

    # The pytest install includes the web packages. Make them unavailable at
    # the import boundary in each fresh process, without replacing loader code.
    runner = """
import sys
from importlib import import_module
from importlib.abc import MetaPathFinder

class WithoutWeb(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition('.')[0] in ('uvicorn', 'starlette'):
            raise ModuleNotFoundError(f'No module named {fullname!r}', name=fullname)

assert not {'uvicorn', 'starlette'} & sys.modules.keys()
sys.meta_path.insert(0, WithoutWeb())
module, command, *args = sys.argv[1:]
raise SystemExit(getattr(import_module(module), command)(args))
"""

    def run(module, command, *args):
        process = subprocess.run(
            [sys.executable, "-I", "-c", runner, module, command, *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert process.returncode == 0, process.stderr
        return process.stdout

    # Use cluster.command so a dependency failure keeps its traceback; the
    # terminal entry point deliberately hides exception details.
    module = "airsweeper.harvest.cluster"
    assert "loaded 1 failed 0" in run(module, "command", settings, "load")
    assert "calls 1 messages 0 signals 1" in run(module, "command", settings, "finalise")
    assert "marked recordings 0 calls 0" in run(
        "airsweeper.harvest.mark_copies", "command", settings, "--apply"
    )
    run("airsweeper.cli", "main", "listen", "conversations", "--dsn-file", dsn)
    assert leases.counts(pg, plan) == {"done": 1, "loaded": 1}
    assert pg.execute("SELECT freq_hz, seconds FROM radio.conversation_parts").fetchall() == [
        (200_000_000, 0.25)
    ]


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

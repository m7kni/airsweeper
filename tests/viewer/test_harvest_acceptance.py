"""Restore selected receipts, not samples, workers or previous load marks."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from airsweeper import cli
from airsweeper.harvest import cluster, leases
from tests.viewer.test_harvest_legacy import capture, digest, queue, result, snapshot

pytest_plugins = ["tests.test_listen_search"]


def export(root, dsn):
    entries = [capture(root, i) for i in range(1, 6)]
    cfg, key, settings = queue(root, dsn, entries)
    results = Path(cfg["results"])
    # Unselected recordings in both layouts. Local ids differ from plan ordinals.
    store = result(results / "store", "loose", [(i, entries[i - 1]) for i in (4, 1, 2)])
    result(results / key / "3/1", "first", [(3, entries[2])])
    manifest = result(results / key / "5/2", "indexed", [(5, entries[4])])
    time = "2026-01-02T00:00:00Z"
    header = {
        "version": 1,
        "plan": key,
        "release": "old",
        "plan_sha256": digest(Path(cfg["plan"])),
        "expected": 3,
        "artifacts": 1,
        "legacy": 2,
        "exported_at": time,
        "controls": [
            {"node": "", "mode": "resume", "hold_load": False},
            {"node": "test", "mode": "drain", "hold_load": False},
        ],
    }
    worker = {
        "ordinal": 5,
        "metadata": entries[4]["metadata"],
        "state": "done",
        "node": "test",
        "attempt": 2,
        "artifact": 2,
        "digest": digest(manifest),
        "accepted": "2026-01-01T13:00:00+01:00",
        "legacy_id": None,
        "loaded": time,
        "load_error": None,
        "error": None,
    }
    old = dict(worker, node=None, attempt=0, artifact=None, digest=digest(store), accepted=None)
    rows = [
        dict(old, ordinal=i, metadata=entries[i - 1]["metadata"], legacy_id=rid)
        for i, rid in ((2, 3), (4, 1))
    ]
    return settings, store, manifest, [header, worker, *rows]


def arguments(path, records, store=None, *, expected=3):
    path.write_text("".join(json.dumps(row) + "\n" for row in records))
    args = ["import-acceptance", "--acceptance", str(path), "--expected", str(expected)]
    if store:
        args.extend(["--legacy", str(store)])
    return args


def test_import_acceptance_from_export(postgres, postgres_template, tmp_path, capsys):
    from tests.viewer.data import servers

    target, dsn = postgres
    settings, store, _, (header, *rows) = export(tmp_path, dsn)
    plan = tmp_path / "plan"
    key, entries = leases.read_plan(plan, header["release"])
    stems = tmp_path / "stems"
    stems.write_text(json.dumps([row["metadata"].removesuffix(".sigmf-meta") for row in rows]))
    receipt = tmp_path / "receipt"
    with servers.copy(postgres_template, "old_queue") as old, servers.connect(old) as source:
        private = tmp_path / "old"
        private.write_text(old)
        private.chmod(0o600)
        leases.seed(source, key, entries, {})
        for row in rows:
            source.execute(
                """UPDATE radio.harvest_job SET state='done',loaded=now(),digest=%(digest)s,
                node=%(node)s,attempt=%(attempt)s,artifact=%(artifact)s,accepted=%(accepted)s,
                legacy_id=%(legacy_id)s WHERE plan=%(plan)s AND ordinal=%(ordinal)s""",
                {**row, "plan": key},
            )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "tools.export_acceptance",
                "--plan",
                plan,
                "--release",
                header["release"],
                "--stems",
                stems,
                "--expected",
                "3",
                "--dsn-file",
                private,
                "--output",
                receipt,
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        assert leases.counts(source, key) == {"ready": 2, "done": 3, "loaded": 3}
    for row in entries:
        Path(row["metadata"]).unlink()

    def run(*args):
        assert cli.main(["cluster", settings, *args, "--legacy", str(store)]) == 0
        return capsys.readouterr().out

    install = ["import-acceptance", "--acceptance", str(receipt), "--expected", "3"]
    run(*install)
    assert leases.counts(target, key) == {"done": 3, "loaded": 0}
    assert "verified 3 failed 0" in run("verify")
    assert "loaded 3 failed 0" in run("load")
    assert "signals 3" in run("finalise")
    assert target.execute("SELECT count(*) FROM radio.reading_minute").fetchone() == (3,)
    run(*install)
    assert "loaded 0 failed 0" in run("load")
    assert leases.counts(target, key) == {"done": 3, "loaded": 3}
    assert leases.mode_of(target, key, "test") == "pause"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("orphan", ["result", "observation"])
def test_import_ownership(postgres, tmp_path, legacy, orphan):
    pg, dsn = postgres
    settings, store, manifest, records = export(tmp_path, dsn)
    source = store if legacy else manifest.parent / "harvest.db"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        if orphan == "result":
            owner = records[2 if legacy else 1]["metadata"]
            db.execute("UPDATE result SET path='missing' WHERE path=?", (owner,))
        else:
            db.execute("UPDATE observations SET recording=99 WHERE recording=1")
    if legacy:
        records[2]["digest"] = records[3]["digest"] = digest(source)
    else:
        body = json.loads(manifest.read_text())
        body["files"]["harvest.db"] = digest(source)
        manifest.write_text(json.dumps(body))
        records[1]["digest"] = digest(manifest)
    pg.execute(leases.SCHEMA, prepare=False)
    with pytest.raises(leases.PlanError, match="inconsistent"):
        cluster.command([settings, *arguments(tmp_path / "export", records, store)])
    assert not pg.execute("SELECT 1 FROM radio.harvest_plan").fetchone()


@pytest.mark.parametrize("folder", [False, True])
@pytest.mark.parametrize("fault", ["owner", "mode"])
def test_closed_store_privacy(postgres, tmp_path, capsys, monkeypatch, folder, fault):
    pg, dsn = postgres
    settings, store, _, (header, _, row, _) = export(tmp_path, dsn)
    header.update(expected=1, artifacts=0, legacy=1)
    install = arguments(tmp_path / "export", [header, row], expected=1)
    pg.execute(leases.SCHEMA, prepare=False)
    target = store.parent if folder else store
    original = Path.lstat

    def metadata(path):
        info = original(path)
        if path != target:
            return info
        fields = list(info)
        if fault == "owner":
            fields[4] = info.st_uid + 1
        else:
            fields[0] = info.st_mode | 0o040
        return os.stat_result(fields)

    def run(*args):
        return cli.main(["cluster", settings, *args, "--legacy", str(store)])

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", metadata)
        with pytest.raises(SystemExit, match=r"owner.*0700.*0600") as refused:
            run(*install)
        assert store.name not in str(refused.value)
        for table in ("harvest_plan", "harvest_control", "harvest_job"):
            assert not pg.execute(f"SELECT 1 FROM radio.{table}").fetchone()

    assert run(*install) == 0
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", metadata)
        with pytest.raises(SystemExit, match=r"owner.*0700.*0600") as refused:
            run("verify")
        assert store.name not in str(refused.value)
        assert run("load") == 0
        out, err = capsys.readouterr()
        assert "loaded 0 failed 1" in out
        assert err.strip() == f"Cannot load --legacy: {refused.value}"
        assert leases.counts(pg, header["plan"]) == {"done": 1, "loaded": 0}

    assert run("verify") == run("load") == 0
    assert leases.counts(pg, header["plan"]) == {"done": 1, "loaded": 1}


def test_import_missing_control(postgres, tmp_path):
    pg, dsn = postgres
    settings, store, _, records = export(tmp_path, dsn)
    cluster.command([settings, *arguments(tmp_path / "export", records, store)])
    plan = records[0]["plan"]
    pg.execute("DELETE FROM radio.harvest_control WHERE plan=%s", (plan,))
    with pytest.raises(leases.PlanError, match="plan has not been seeded"):
        cluster.command([settings, "load", "--legacy", str(store)])
    assert leases.counts(pg, plan) == {"done": 3, "loaded": 0}


def test_import_load_errors(postgres, tmp_path, capsys):
    pg, dsn = postgres
    settings, store, _, records = export(tmp_path, dsn)
    cluster.command([settings, *arguments(tmp_path / "export", records, store)])
    pg.execute("UPDATE radio.harvest_job SET load_error='OSError' WHERE ordinal=4")
    capsys.readouterr()
    cluster.command([settings, "status"])
    assert json.loads(capsys.readouterr().out)["failed_ordinals"] == [4]


def test_import_acceptance(postgres, tmp_path, capsys):
    pg, dsn = postgres
    settings, store, _, records = export(tmp_path, dsn)
    cfg = cluster.settings(Path(settings))
    plan = records[0]["plan"]
    before = snapshot(Path(cfg["results"]))
    args = arguments(tmp_path / "export", records, store)

    def act(*options):
        assert cli.main(["cluster", settings, *options]) == 0
        return capsys.readouterr().out

    def jobs():
        return pg.execute("SELECT * FROM radio.harvest_job ORDER BY ordinal").fetchall()

    act(*args)
    assert leases.counts(pg, plan) == {"done": 3, "loaded": 0}
    assert leases.mode_of(pg, plan, "test") == "pause"
    assert leases.claim(pg, plan, cfg, []) is None
    status = json.loads(act("status"))
    assert (status["plan_size"], status["total"], status["omitted"]) == (5, 3, 2)
    assert not status["failed_ordinals"]
    assert not Path(cfg["spool"]).exists()
    assert pg.execute("""SELECT ordinal,node,attempt,artifact,accepted,legacy_id,digest
          FROM radio.harvest_job ORDER BY ordinal""").fetchall() == [
        (2, None, 0, None, None, 3, records[2]["digest"]),
        (4, None, 0, None, None, 1, records[3]["digest"]),
        (
            5,
            "test",
            2,
            2,
            datetime.fromisoformat("2026-01-01T12:00:00Z"),
            None,
            records[1]["digest"],
        ),
    ]
    initial = jobs()
    act(*args)
    assert jobs() == initial
    assert "verified 3 failed 0" in act("verify", "--legacy", str(store))
    assert "loaded 3 failed 0" in act("load", "--legacy", str(store))
    assert "calls 0 messages 0 signals 3" in act("finalise", "--legacy", str(store))
    assert leases.counts(pg, plan) == {"done": 3, "loaded": 3}
    loaded = jobs()
    act(*args)
    assert "loaded 0 failed 0" in act("load", "--legacy", str(store))
    assert pg.execute("SELECT version FROM radio.decoder ORDER BY version").fetchall() == [
        ("old-2",),
        ("old-4",),
        ("old-5",),
    ]
    leases.hold(pg, plan, "test", True)
    with pytest.raises(leases.PlanError):
        cluster.command([settings, *args])
    assert pg.execute(
        "SELECT hold_load FROM radio.harvest_control WHERE node='test'"
    ).fetchone() == (True,)
    pg.execute("DELETE FROM radio.harvest_control WHERE node='test'")
    records[1]["node"] = "other"
    with pytest.raises(leases.PlanError):
        cluster.command([settings, *arguments(tmp_path / "export", records, store)])
    assert jobs() == loaded
    assert snapshot(Path(cfg["results"])) == before


@pytest.mark.parametrize("legacy", [False, True])
def test_import_acceptance_single_source(postgres, tmp_path, monkeypatch, legacy):
    pg, dsn = postgres
    settings, store, _, records = export(tmp_path, dsn)
    monkeypatch.chdir(tmp_path)
    header = dict(records[0], expected=1, artifacts=int(not legacy), legacy=int(legacy))
    selected = records[2 if legacy else 1]
    selected["loaded"] = None
    Path(selected["metadata"]).unlink()
    args = arguments(tmp_path / "export", [header, selected], expected=1)
    source = ["--legacy", str(store.relative_to(tmp_path))] if legacy else []
    cluster.command([settings, *args, *source])
    assert leases.counts(pg, header["plan"]) == {"done": 1, "loaded": 0}
    cluster.command([settings, "load", *source])
    cluster.command([settings, "finalise", *source])
    assert pg.execute("SELECT version FROM radio.decoder").fetchall() == [
        ("old-2" if legacy else "old-5",)
    ]


def test_import_acceptance_refusals(postgres, tmp_path):
    pg, dsn = postgres
    settings, store, manifest, records = export(tmp_path, dsn)
    header, worker, old, last = records
    pg.execute(leases.SCHEMA, prepare=False)

    def refuse(*rows):
        args = arguments(tmp_path / "export", rows or records, store)
        with pytest.raises(leases.PlanError):
            cluster.command([settings, *args])
        for table in ("harvest_plan", "harvest_control", "harvest_job"):
            assert not pg.execute(f"SELECT 1 FROM radio.{table}").fetchone()

    with pytest.raises(leases.PlanError):
        cluster.command([settings, *arguments(tmp_path / "export", records)])
    with pytest.raises(leases.PlanError):
        cluster.command([settings, *arguments(tmp_path / "export", records, store, expected=4)])
    wide, local = header["controls"]
    for change in (
        {"plan": "0" * 64},
        {"release": "different"},
        {"plan_sha256": "0" * 64},
        {"expected": 2},
        {"legacy": 1, "artifacts": 2},
        {"controls": []},
        {"controls": [local]},
        {"controls": [dict(wide, hold_load=True)]},
        {"controls": [wide, dict(local, hold_load=True)]},
        {"controls": [dict(wide, hold_load=0)]},
        {"controls": [dict(wide, mode="other")]},
    ):
        refuse(header | change, worker, old, last)
    for change in (
        {"ordinal": 6},
        {"metadata": old["metadata"]},
        {"state": "ready"},
        {"error": "failed"},
        {"load_error": "failed"},
        {"digest": "0" * 64},
        {"attempt": 1},
        {"accepted": None},
        {"legacy_id": 1},
        {"artifact": 3, "attempt": 3},
        {"extra": None},
    ):
        refuse(header, worker | change, old, last)
    refuse(header, worker, old)
    refuse(header, worker, old, old)
    for change in ({"node": "test"}, {"legacy_id": 2}, {"digest": "a" * 64}, {"attempt": 1}):
        refuse(header, worker, old, last | change)
    # A genuine manifest for a different recording must not suffice.
    other = result(manifest.parent.parent / "4", "first", [(2, {"metadata": old["metadata"]})])
    refuse(header, dict(worker, attempt=4, artifact=4, digest=digest(other)), old, last)
    duplicate = result(manifest.parent.parent / "5", "indexed", [(2, worker)])
    refuse(header, dict(worker, attempt=5, artifact=5, digest=digest(duplicate)), old, last)
    (manifest.parent / "checks/read.json").write_text("{}")
    refuse()
    manifest.unlink()
    refuse()

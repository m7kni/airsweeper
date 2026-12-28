"""Export invented acceptances without opening a recording or changing the source."""

import hashlib
import json
import subprocess
import sys
from datetime import datetime

import pytest


def test_export_selected(postgres_template, tmp_path):
    from tests.viewer.data import servers

    plan = tmp_path / "plan"
    paths = ["/first/a.sigmf-meta", "/first/b.sigmf-meta", "/other/c.sigmf-meta"]
    raw = b"".join(
        json.dumps({"metadata": p, "channels": ["x"], "memory_mib": 1}).encode() + b"\r\n"
        for p in paths
    )
    plan.write_bytes(raw)
    identity = hashlib.sha256(b"invented\0" + raw).hexdigest()
    stems = tmp_path / "stems"
    stems.write_text('["/other/c", "a"]')
    output = tmp_path / "output"
    secret = tmp_path / "dsn"

    def run(*, expected=2, release="invented", success=False, existing=False):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "tools.export_acceptance",
                "--plan",
                str(plan),
                "--release",
                release,
                "--stems",
                str(stems),
                "--expected",
                str(expected),
                "--dsn-file",
                str(secret),
                "--output",
                str(output),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if success:
            assert result.returncode == 0, result.stderr
        else:
            assert result.returncode != 0
            assert output.exists() == existing
        for value in [identity, "invented", "/first/", "/other/", str(tmp_path), "confidential"]:
            assert value not in result.stdout + result.stderr

    with servers.copy(postgres_template, "export_test") as dsn, servers.connect(dsn) as pg:
        secret.write_text(dsn)
        secret.chmod(0o600)
        pg.execute("""CREATE TABLE radio.harvest_control(plan text, node text, mode text, hold_load boolean);
        CREATE TABLE radio.jobs(plan text, ordinal int, state text, node text, attempt bigint,
            artifact bigint, digest text, accepted timestamptz, legacy_id bigint, loaded timestamptz,
            load_error text, error text);
        CREATE VIEW radio.harvest_job AS SELECT * FROM radio.jobs
            WHERE current_setting('transaction_read_only')='on'
              AND current_setting('transaction_isolation')='repeatable read'""")
        pg.execute(
            "INSERT INTO radio.harvest_control VALUES (%s,'','pause',false),(%s,'worker','drain',false)",
            (identity, identity),
        )
        pg.execute(
            """INSERT INTO radio.jobs VALUES
          (%s,1,'done','worker',2,2,repeat('a',64),'2001-01-01 00:00+00',NULL,now(),NULL,NULL),
          (%s,2,'ready',NULL,0,NULL,NULL,NULL,NULL,NULL,NULL,NULL),
          (%s,3,'done',NULL,0,NULL,repeat('b',64),NULL,7,now(),NULL,NULL)""",
            (identity,) * 3,
        )
        run(success=True)
        assert output.stat().st_mode & 0o777 == 0o600
        original = output.read_bytes()
        header, first, last = map(json.loads, original.splitlines())
        assert datetime.fromisoformat(header.pop("exported_at")).tzinfo
        assert header == {
            "version": 1,
            "plan": identity,
            "plan_sha256": hashlib.sha256(raw).hexdigest(),
            "release": "invented",
            "expected": 2,
            "artifacts": 1,
            "legacy": 1,
            "controls": [
                {"node": "", "mode": "pause", "hold_load": False},
                {"node": "worker", "mode": "drain", "hold_load": False},
            ],
        }
        common = {"state": "done", "loaded": None, "error": None, "load_error": None}
        assert first == dict(
            common,
            ordinal=1,
            metadata=paths[0],
            node="worker",
            attempt=2,
            artifact=2,
            digest="a" * 64,
            accepted="2001-01-01T00:00:00+00:00",
            legacy_id=None,
        )
        assert last == dict(
            common,
            ordinal=3,
            metadata=paths[2],
            node=None,
            attempt=0,
            artifact=None,
            digest="b" * 64,
            accepted=None,
            legacy_id=7,
        )
        output.rename(tmp_path / "saved")
        output.symlink_to(tmp_path / "saved")
        run(success=False, existing=True)
        assert output.is_symlink() and output.read_bytes() == original
        output.unlink()
        run(expected=1)
        run(release="different")
        secret.chmod(0o644)
        run()
        secret.chmod(0o600)
        for selection in ['["a","/first/a"]', '["b","c"]', '["absent","a"]']:
            stems.write_text(selection)
            run()
        stems.write_text('["a", "c"]')
        pg.execute(
            "CREATE TEMP TABLE controls AS TABLE radio.harvest_control; CREATE TEMP TABLE jobs AS TABLE radio.jobs"
        )
        for statement in [
            "UPDATE radio.harvest_control SET hold_load=true WHERE node='worker'",
            "DELETE FROM radio.harvest_control WHERE node=''",
            "UPDATE radio.harvest_control SET mode='bad'",
            "DELETE FROM radio.jobs WHERE ordinal=1",
            "INSERT INTO radio.jobs SELECT * FROM radio.jobs WHERE ordinal=3",
            "UPDATE radio.jobs SET legacy_id=3 WHERE ordinal=1",
            "UPDATE radio.jobs SET attempt=1 WHERE ordinal=3",
            "UPDATE radio.jobs SET accepted=NULL WHERE ordinal=1",
            "UPDATE radio.jobs SET digest='bad' WHERE ordinal=3",
            "UPDATE radio.jobs SET load_error='confidential' WHERE ordinal=3",
            "UPDATE radio.jobs SET error='confidential' WHERE ordinal=1",
        ]:
            pg.execute(statement)
            run()
            pg.execute(
                "TRUNCATE radio.harvest_control, radio.jobs; INSERT INTO radio.harvest_control TABLE controls; INSERT INTO radio.jobs TABLE jobs"
            )
        assert pg.execute(
            "SELECT ordinal FROM radio.jobs WHERE loaded IS NOT NULL ORDER BY ordinal"
        ).fetchall() == [(1,), (3,)]


def test_interrupted_export_leaves_no_partial_file(tmp_path, monkeypatch):
    from tools import export_acceptance

    def fail_sync(fd):
        raise OSError("disk full")

    monkeypatch.setattr(export_acceptance.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="disk full"):
        export_acceptance._write(tmp_path / "output", {"expected": 1}, [{"ordinal": 1}])
    assert not list(tmp_path.iterdir())


def test_ambiguous_stem():
    from tools.export_acceptance import select

    raw = b"\n".join(
        json.dumps(
            {"metadata": f"/{folder}/same.sigmf-meta", "channels": ["x"], "memory_mib": 1}
        ).encode()
        for folder in ("one", "two")
    )
    with pytest.raises(ValueError):
        select(raw, ["same"], 1)
    assert select(raw, ["/one/same"], 1) == {1: "/one/same.sigmf-meta"}

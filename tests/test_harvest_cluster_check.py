"""Read-only node checks with synthetic samples and a stand-in PostgreSQL driver."""

import hashlib
import json
import os
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.synth.scene import mix, write_scene

PRIVATE = "synthetic private detail"


class Server:
    offset = 0
    writable = True
    grants = (True, True, True)
    extensions = ("vector", "pg_search", "postgis")

    def __init__(self):
        self.read_only = False

    def transaction(self):
        return nullcontext()

    def execute(self, sql):
        if sql == "SET TRANSACTION READ ONLY":
            self.read_only = True
            return
        assert self.read_only
        if sql.startswith("SET LOCAL statement_timeout"):
            return
        assert sql.strip().startswith("SELECT")
        if "pg_extension" in sql:
            return [(name,) for name in self.extensions]
        return SimpleNamespace(
            fetchone=lambda: (time.time() + self.offset, False, not self.writable, *self.grants)
        )


@pytest.fixture
def node(tmp_path, monkeypatch):
    pg = Server()
    driver = SimpleNamespace(connect=lambda *a, **k: nullcontext(pg), Error=RuntimeError)
    monkeypatch.setitem(sys.modules, "psycopg", driver)
    settings = tmp_path / "node.json"
    for name in ("spool", "results"):
        (tmp_path / name).mkdir(mode=0o700)
    (tmp_path / "results" / ".airsweeper-share").write_text("synthetic")
    login = tmp_path / "writer.dsn"
    login.write_text(PRIVATE)
    login.chmod(0o600)
    samples = mix([], 0, 48000, 1, np.random.default_rng(1))
    write_scene(tmp_path, "example", samples, 200000000, 48000)
    plan = tmp_path / "jobs.jsonl"
    plan.write_text(
        json.dumps(
            {
                "metadata": str(tmp_path / "example.sigmf-meta"),
                "channels": ["200000000:10000:observe"],
                "memory_mib": 512,
            }
        )
        + "\n"
    )
    cfg = {
        "node": "one",
        "release": "synthetic",
        "plan": str(plan),
        "dsn_file": str(login),
        "spool": str(tmp_path / "spool"),
        "results": str(tmp_path / "results"),
        "workers": 1,
        "threads": 1,
        "budget_mib": 1024,
        "copy_slots": 1,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
        "lease_seconds": 10,
        "share_id": "synthetic",
    }
    settings.write_text(json.dumps(cfg))
    settings.chmod(0o600)
    return settings, cfg, pg


def files(root):
    return {
        p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None) for p in root.rglob("*")
    }


def test_check_changes_nothing(node, tmp_path, capsys):
    settings, _, server = node
    before = files(tmp_path)
    assert cli.main(["cluster-check", str(settings)]) == 0
    assert server.read_only and files(tmp_path) == before
    output = capsys.readouterr()
    assert "Ready" in output.out and not output.err


def test_check_deferred_plan_before_upload(node, tmp_path, capsys):
    settings, cfg, server = node
    assert cli.main(["cluster-plan", str(tmp_path), "--defer-scan"]) == 0
    manifest = capsys.readouterr().out
    Path(cfg["plan"]).write_text(manifest)
    assert cli.main(["cluster-check", str(settings)]) == 0
    assert hashlib.sha256(b"synthetic\0" + manifest.encode()).hexdigest() in capsys.readouterr().out
    row = json.loads(manifest)
    row["metadata"] = str(tmp_path / "remote" / "example.sigmf-meta")
    Path(cfg["plan"]).write_text(json.dumps(row))
    assert cli.main(["cluster-check", str(settings)]) == 1
    settings.write_text(json.dumps(dict(cfg, input="mock:stage")))
    assert cli.main(["cluster-check", str(settings)]) == 0
    assert server.read_only


def test_check_reports_independent_repairs(node, tmp_path, capsys, monkeypatch):
    settings, cfg, server = node
    server.grants = (False, False, False)
    server.extensions = ("vector",)
    server.offset = 30
    server.writable = False
    monkeypatch.setenv("PATH", str(tmp_path))
    plan = Path(cfg["plan"])
    row = json.loads(plan.read_text())
    row.update(channels=["200000000:10000:packet-flex"])
    plan.write_text(json.dumps(row))
    cfg.update(floor_bytes=2**60, result_floor_bytes=2**60, share_id="different")
    settings.write_text(json.dumps(cfg))
    before = files(tmp_path)
    assert cli.main(["cluster-check", str(settings)]) == 1
    report = capsys.readouterr()
    for detail in (
        "pg_search",
        "postgis",
        "read-only",
        "USAGE",
        "TEMP",
        "Synchronise",
        "spool",
        "results",
        "share_id",
        "packet-flex",
        "multimon-ng",
    ):
        assert detail in report.err
    assert "Ready" not in report.out
    assert files(tmp_path) == before


def test_no_private_errors(node, monkeypatch, capsys):
    settings, cfg, _ = node

    def fail(*args, **kwargs):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(sys.modules["psycopg"], "connect", fail)
    assert cli.main(["cluster-check", str(settings)]) == 1
    result = capsys.readouterr()
    assert "PostgreSQL" in result.err and PRIVATE not in result.out + result.err
    for path in (Path(cfg["dsn_file"]), settings):
        path.chmod(0o644)
        assert cli.main(["cluster-check", str(settings)]) == 1
        assert "0600" in capsys.readouterr().err
        path.chmod(0o600)


def test_decoder_path_is_the_worker_path(node, monkeypatch, tmp_path, capsys):
    settings, cfg, _ = node
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    program = tmp_path / "multimon-ng"
    program.write_text("#!/bin/sh\nexit 1\n")
    program.chmod(0o700)
    plan = Path(cfg["plan"])
    row = json.loads(plan.read_text())
    row.update(channels=["200000000:10000:packet-flex"])
    plan.write_text(json.dumps(row))
    cfg.update(env={"PATH": str(tmp_path)})
    settings.write_text(json.dumps(cfg))
    assert cli.main(["cluster-check", str(settings)]) == 0
    assert os.environ["PATH"] == str(empty)
    cfg.update(env={"PATH": 1})
    settings.write_text(json.dumps(cfg))
    assert cli.main(["cluster-check", str(settings)]) == 1
    assert "env" in capsys.readouterr().err


def test_node_extra_decoder_selection(node, monkeypatch, tmp_path):
    from airsweeper.harvest import readers

    settings, cfg, _ = node
    plan = Path(cfg["plan"])
    row = json.loads(plan.read_text())
    row.update(channels=["200000000:10000:packet-flex"])
    plan.write_text(json.dumps(row))
    extra = tmp_path / "extras" / "multimon-ng"
    extra.parent.mkdir()
    extra.write_text("#!/bin/sh\nexit 1\n")
    extra.chmod(0o700)
    directory = "AIRSWEEPER_DECODER_DIR"
    preference = "AIRSWEEPER_PREFER_MULTIMON_NG"
    monkeypatch.setenv(directory, str(tmp_path / "absent"))
    monkeypatch.delenv(preference, raising=False)
    cfg["env"] = {"PATH": str(tmp_path), directory: str(extra.parent)}
    settings.write_text(json.dumps(cfg))
    assert cli.main(["cluster-check", str(settings)]) == 0, "node-only multimon-ng rejected"

    # Both files count as installed. Observe the actual selection before preflight
    # reduces it to a presence flag, without starting either decoder.
    installed = tmp_path / "multimon-ng"
    installed.write_text("#!/bin/sh\nexit 2\n")
    installed.chmod(0o700)
    selected = []
    lookup = readers.find

    def resolve(name):
        path = lookup(name)
        selected.append(path)
        return path

    monkeypatch.setattr(readers, "find", resolve)
    for prefer in ("0", "1"):
        cfg["env"][preference] = prefer
        settings.write_text(json.dumps(cfg))
        assert cli.main(["cluster-check", str(settings)]) == 0
        assert os.environ[directory] == str(tmp_path / "absent")
        assert preference not in os.environ
    assert selected == [str(installed), str(extra)]


def test_check_missing_input_and_invalid_plan(node, tmp_path, capsys):
    settings, cfg, _ = node
    plan = Path(cfg["plan"])
    row = json.loads(plan.read_text())
    (tmp_path / "example.sigmf-data").unlink()
    for change, message in [
        ({}, "input"),
        ({"channels": ["bad"]}, "channels"),
        ({"memory_mib": 2048}, "fits no node"),
        ({"metadata": "relative"}, "cluster-plan"),
    ]:
        plan.write_text(json.dumps(row | change))
        assert cli.main(["cluster-check", str(settings)]) == 1
        assert message in capsys.readouterr().err

"""The setup recipe creates a private project with a single image and two local spools."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest


def test_create_private_project(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "deploy" / "cluster" / "setup.py"
    root = tmp_path / "new project"
    image = "sha256:" + "a" * 64
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: image + "\n")
    monkeypatch.setattr(sys, "argv", [str(source), str(root), "local-image"])
    monkeypatch.setattr(os, "getuid", lambda: 1234)
    monkeypatch.setattr(os, "getgid", lambda: 1235)
    mask = os.umask(0o022)
    try:
        runpy.run_path(str(source), run_name="__main__")
        writer = (root / "database/writer").read_bytes()
        assert writer and writer != (root / "database/admin").read_bytes()
        reader = (root / "database/reader").read_bytes()
        assert reader and reader != writer
        assert reader in (root / "viewer/read.dsn").read_bytes()
        assert writer not in (root / "viewer/read.dsn").read_bytes()
        assert all(p.stat().st_mode & 0o077 == 0 for p in (root, *root.rglob("*")))
        assert "NODE_USER=1234:1235" in (root / ".env").read_text()
        marker = (root / "shared/results/.airsweeper-share").read_text().strip()
        assert marker
        for node in ("one", "two"):
            config = root / node / "config"
            settings = json.loads((config / "node.json").read_bytes())
            assert settings["node"] == node
            assert settings["release"] == image
            assert settings["share_id"] == marker
            assert writer in (config / "writer.dsn").read_bytes()
            assert (root / node / "spool").is_dir()
        assert not (root / "one/spool").samefile(root / "two/spool")
        for name in ("compose.yml", ".env", "init.sql", "cluster-setup@.service", "example.py"):
            assert writer not in (root / name).read_bytes()
            assert reader not in (root / name).read_bytes()
        with pytest.raises(SystemExit) as error:
            runpy.run_path(str(source), run_name="__main__")
        assert error.value.code == 2
        assert (root / "database/writer").read_bytes() == writer
    finally:
        os.umask(mask)

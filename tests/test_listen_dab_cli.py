"""Invented DAB samples and an isolated welle-cli stand-in, never a receiver."""

import json
import sqlite3
import sys
from contextlib import closing
from importlib import import_module

import numpy as np
import pytest

from airsweeper.listen_readers import ReaderError
from airsweeper.synth.ofdm import dab


@pytest.fixture
def samples():
    return dab(np.random.default_rng(73), 0.192)


@pytest.fixture
def install(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PRIVATE_SETTING", "not for children")

    def create(*, version="v2.7-0-g512558d", code=0, output=True, second_ensemble=False):
        program = tmp_path / "welle-cli"
        program.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
assert Path.home() == Path.cwd()
assert not (Path.cwd().stat().st_mode & 0o077)
assert 'PRIVATE_SETTING' not in os.environ
print('welle-cli {version}', file=sys.stderr)
if sys.argv[1:] == ['-v']:
    sys.exit(0)
assert sys.argv[1:5] == ['-T', '-p', '', '-f'] and len(sys.argv) == 6
source = Path(sys.argv[5])
assert source.name.endswith('.u8.iq') and source.resolve().parent == Path.cwd()
data = source.read_bytes()
assert len(data) == 2 * 393216 and min(data) < 100 and max(data) > 156
print('private diagnostic', file=sys.stderr)
if {output}:
    print('Ensemble name id: abcd')
    print('Ensemble label: invented')
    print('New Service: 0xface')
    print('New Service: 0xFACE')
    print('New Service: 0x1111face')
    print('New Service: 0x123456789')
    print('DLS: private text')
    if {second_ensemble}:
        print('Ensemble name id: abce')
sys.exit({code})
""")
        program.chmod(0o700)

    return create


def test_dab_snapshot(install, samples, capsys):
    install()
    adapter = import_module("airsweeper.listen_dab_cli")
    assert adapter.status() == "available"
    [(delay, check, fields)] = adapter.read(samples, 2_048_000, "dab-cli")
    assert delay == 0 and check is None
    assert fields == {
        "certainty": "measured",
        "timing": "window",
        "ensemble_id": 0xABCD,
        "service_ids": [0xFACE, 0x1111FACE],
        "measurements": [{"name": "dab_services", "value": 2, "unit": "count"}],
    }
    assert capsys.readouterr() == ("", "")
    install(second_ensemble=True)
    [(_, _, ambiguous)] = adapter.read(samples, 2_048_000, "dab-cli")
    assert ambiguous == {
        "certainty": "measured",
        "timing": "window",
        "measurements": [{"name": "dab_services", "value": 2, "unit": "count"}],
    }


def test_dab_offline_command(tmp_path, monkeypatch, install, samples):
    from airsweeper import cli
    from airsweeper.synth.scene import write_scene

    install()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    write_scene(tmp_path / "recordings", "ensemble", samples, 200000000, 2048000)
    db = tmp_path / "private.db"
    args = [
        "listen",
        "200",
        "--mode",
        "dab-cli",
        "--save-data",
        "--database",
        str(db),
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(db)) as conn:
        [(raw,)] = conn.execute("SELECT fields FROM observations WHERE protocol='dab-cli'")
        fields = json.loads(raw)["decoded"]
        assert fields["measurements"] == [{"name": "dab_services", "value": 2, "unit": "count"}]
        assert fields["ensemble_id"] == 0xABCD
        assert fields["service_ids"] == [0xFACE, 0x1111FACE]
        assert "invented" not in raw and "private text" not in raw
        assert not conn.execute("SELECT 1 FROM messages").fetchall()


@pytest.mark.parametrize(
    ("settings", "status", "reason"),
    [
        (None, "missing", "missing"),
        ({"version": "v2.8"}, "incompatible", "incompatible"),
        ({"code": 11}, "available", "failed"),
        ({"output": False}, "available", "output"),
    ],
)
def test_dab_errors(install, samples, settings, status, reason, capsys):
    if settings is not None:
        install(**settings)
    adapter = import_module("airsweeper.listen_dab_cli")
    assert adapter.status() == status
    with pytest.raises(ReaderError, match=reason) as caught:
        list(adapter.read(samples, 2_048_000, "dab-cli"))
    assert "private" not in str(caught.value)
    assert capsys.readouterr() == ("", "")

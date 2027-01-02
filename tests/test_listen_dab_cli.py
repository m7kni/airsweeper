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
    print('  [0xface] TEST ONE [component 1 ASCTy: DAB+ ]', file=sys.stderr)
    print('  [0x1111face] TEST LONG [component 1]', file=sys.stderr)
    print('  [0xbeef] Unlisted label [component 1]', file=sys.stderr)
    print('{{"UTCTime":{{"year":2026,"month":2,"day":30,"hour":14,"minutes":5,"seconds":0}}}}')
    print('{{"UTCTime":{{"year":2026,"month":2,"day":28,"hour":14,"minutes":5,"seconds":0}}}}')
    print('[0xface] DLS: private text')
    print('[0xbeef] DLS: unlisted service')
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
        "ensemble_label": "invented",
        "service_ids": [0xFACE, 0x1111FACE],
        "service_labels": [
            {"id": 0xFACE, "labels": ["TEST ONE"]},
            {"id": 0x1111FACE, "labels": ["TEST LONG"]},
        ],
        "dls": [{"service_id": 0xFACE, "text": "private text"}],
        "parties": [{"scheme": "dab-eid", "role": "sender", "value": "ABCD"}],
        "dab_time": {"year": 2026, "month": 2, "day": 28, "hour": 14, "minutes": 5, "seconds": 0},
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


def test_dab_offline_command(tmp_path, monkeypatch, install, samples, capsys):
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
        "--database",
        str(db),
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
    ]
    assert cli.main(args) == 1
    assert not db.exists()
    assert "private text" not in "".join(capsys.readouterr())
    assert cli.main([*args, "--save-data"]) == 0
    assert "private text" not in "".join(capsys.readouterr())
    with closing(sqlite3.connect(db)) as conn:
        [(raw,)] = conn.execute("SELECT fields FROM observations WHERE protocol='dab-cli'")
        fields = json.loads(raw)["decoded"]
        assert fields["measurements"] == [{"name": "dab_services", "value": 2, "unit": "count"}]
        assert fields["ensemble_id"] == 0xABCD
        assert fields["ensemble_label"] == "invented"
        assert fields["service_ids"] == [0xFACE, 0x1111FACE]
        assert (
            "private text" in raw and "unlisted service" not in raw and "Unlisted label" not in raw
        )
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


def test_dab_structured_labels_and_time(install, samples):
    install()
    adapter = import_module("airsweeper.listen_dab_cli")
    [(delay, check, fields)] = adapter.read(samples, 2_048_000, "dab-cli")
    assert delay == 0 and check is None
    assert fields["ensemble_id"] == 0xABCD
    assert fields["ensemble_label"] == "invented"
    assert fields["service_ids"] == [0xFACE, 0x1111FACE]
    assert fields["service_labels"] == [
        {"id": 0xFACE, "labels": ["TEST ONE"]},
        {"id": 0x1111FACE, "labels": ["TEST LONG"]},
    ]
    assert fields["dls"] == [{"service_id": 0xFACE, "text": "private text"}]
    assert "content" not in fields and "unlisted service" not in json.dumps(fields)
    # Near-miss: ambiguous second ensemble must omit ensemble label and ids.
    install(second_ensemble=True)
    [(_, _, ambiguous)] = adapter.read(samples, 2_048_000, "dab-cli")
    assert (
        not {"ensemble_id", "ensemble_label", "content", "dab_time", "dls", "service_labels"}
        & ambiguous.keys()
    )

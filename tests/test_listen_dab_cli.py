"""Invented DAB samples and an isolated welle-cli stand-in, never a receiver."""

import sys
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

    def create(*, version="v2.7-0-g512558d", code=0, output=True):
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
        "measurements": [{"name": "dab_services", "value": 2, "unit": "count"}],
    }
    assert capsys.readouterr() == ("", "")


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

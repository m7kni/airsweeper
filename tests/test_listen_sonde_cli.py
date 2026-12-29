"""Offline stand-ins for the auto_rx v1.9.1 IQ decoders. No radio or network."""

import json
import sys

import numpy as np
import pytest

from airsweeper import listen_sonde_cli
from airsweeper.listen_readers import ReaderError
from airsweeper.synth import sondes


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("AUTORX_DIR", str(tmp_path))
    monkeypatch.setenv("PRIVATE_SETTING", "not for children")
    return tmp_path


def _program(folder, name, body):
    path = folder / name
    path.write_text(f"#!{sys.executable}\nimport sys, os, wave\n" + body)
    path.chmod(0o700)


@pytest.mark.parametrize(
    ("mode", "program", "kind", "subtype", "check"),
    [
        ("imet4", "imet4iq", "IMET", None, "GPS and PTU CRC"),
        ("imet54", "imet54mod", "IMET5", "iMet-54", "CRC or ECC"),
        ("lms6", "lms6Xmod", "LMS", "LMS6-403", "frame CRC"),
        ("meisei", "meisei100mod", "MEISEI", "IMS100", "BCH"),
        ("meisei", "meisei100mod", "MEISEI", "RS11G", "BCH"),
    ],
)
def test_sonde_iq_report(folder, mode, program, kind, subtype, check):
    rng = np.random.default_rng(11)
    iq = getattr(sondes, mode)(rng, 2)
    lat, lon = rng.random(2)
    report = {"type": kind, "id": "TEST", "frame": 8, "lat": lat, "lon": lon, "alt": 240, "sats": 8}
    if subtype:
        report["subtype"] = subtype
    else:
        report.update(id="iMet", temp=4, humidity=12)
    flag = "--iq" if mode == "imet4" else "--IQ"
    _program(
        folder,
        program,
        f"""
assert os.getcwd() == os.environ['HOME'] and 'PRIVATE_SETTING' not in os.environ
assert '--json' in sys.argv and '--lpIQ' in sys.argv
assert sys.argv[sys.argv.index({flag!r}) + 1] == '0.0'
with wave.open(sys.stdin.buffer, 'rb') as wav:
    assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (2, 2, 48000)
    assert wav.getnframes() == 96000 and any(wav.readframes(96000))
print('sample_rate: 48000', file=sys.stderr)
print('human readable diagnostic')
print({json.dumps(report)!r})
print({json.dumps(dict(report, frame=9, sats=0))!r})
print({json.dumps(dict(report, frame=10, encrypted=True))!r})
""",
    )
    first, second = listen_sonde_cli.read(iq, 48000, mode)
    delay, label, fields = first
    assert (delay, label, fields["type"]) == (0, check, mode)
    assert fields["telemetry"] == report
    assert (fields["latitude"], fields["longitude"], fields["altitude_m"]) == (lat, lon, 240)
    assert {"name": "alt", "value": 240, "unit": "m"} in fields["measurements"]
    # imet4iq supplies a constant product label, not a transmitter identity.
    assert fields["parties"] == (
        [] if mode == "imet4" else [{"scheme": "sonde", "role": "sender", "value": "TEST"}]
    )
    assert second[0] == 1 and "latitude" not in second[2]

    from tests.test_listen_amateur import _decode

    batch = _decode(folder, iq, mode, 48000)
    [position] = batch.positions
    assert (position["latitude"], position["longitude"], position["format"]) == (lat, lon, mode)
    [message] = batch.messages
    assert message["check"] == check and message["decoded"] == second[2]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (None, "missing"),
        ("print('PRIVATE'); sys.exit(7)", "status 7"),
        ("print('PRIVATE')", "incompatible"),
        ("print('sample_rate: 48000', file=sys.stderr); print('{PRIVATE')", "incompatible"),
        (
            (
                "print('sample_rate: 48000', file=sys.stderr); "
                'print(\'{"type":"IMET5","frame":1,"id":"PRIVATE"}\')'
            ),
            "incompatible",
        ),
    ],
)
def test_sonde_iq_failure(folder, body, reason, capsys):
    if body:
        _program(folder, "imet4iq", body)
    iq = sondes.imet4(np.random.default_rng(3), 1)
    with pytest.raises(ReaderError, match=f"imet4iq.*{reason}") as exc:
        list(listen_sonde_cli.read(iq, 48000, "imet4"))
    assert "PRIVATE" not in str(exc.value)
    assert capsys.readouterr() == ("", "")


def test_meisei_missing_serial():
    report = {"type": "MEISEI", "id": "IMS100-xxxxxx", "frame": 1}
    (fields,) = listen_sonde_cli.records(json.dumps(report).encode(), "meisei")
    assert fields["parties"] == []


def test_sonde_iq_quiet(folder):
    _program(folder, "imet4iq", "print('sample_rate: 48000', file=sys.stderr)")
    iq = sondes.imet4(np.random.default_rng(3), 1)
    assert list(listen_sonde_cli.read(iq, 48000, "imet4")) == []

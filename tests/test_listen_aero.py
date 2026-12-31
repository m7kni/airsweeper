"""Invented output units for the external file-only 1200 bit/s Aero front end."""

import json
import os
import sqlite3
import sys
from contextlib import closing
from io import BytesIO

import numpy as np
import pytest
from scipy.signal import fftconvolve

from airsweeper import cli, listen_space
from airsweeper.channel import Channel
from airsweeper.harvest import events, readers
from airsweeper.listen_aero import count_signal_units
from airsweeper.listen_readers import ReaderError
from airsweeper.model import Candidate, Span
from airsweeper.synth.scene import write_scene
from tests.test_listen import _tool

# The check bytes were computed independently using CRC-HQX with reflected input and output.
FIRST = b"0123456789\x16\x3c"
SECOND = b"abcdefghij\x55\xd0"
MODE = "inmarsat-aero-1200"
HZ = 1_500_000_000  # invented tune, not a channel list or station


def _wave():
    """One invented Aero 1200 bit/s baseband fixture, independent of the adapter."""
    bits = np.unpackbits(np.frombuffer(FIRST * 6, dtype=np.uint8), bitorder="little")
    lfsr, state = 0x4D4B, 0
    coded = []
    for bit in bits:
        feedback = (lfsr ^ (lfsr >> 14)) & 1
        lfsr = ((lfsr << 1) | feedback) & 0x7FFF
        state = ((state << 1) | (int(bit) ^ feedback)) & 0x7F
        coded.extend((state & polynomial).bit_count() & 1 for polynomial in (109, 79))
    interleaved = np.empty((2, 9, 64), dtype=np.uint8)
    interleaved[:, :, np.arange(64) * 27 % 64] = np.array(coded, np.uint8).reshape(2, 9, 64)
    sync = [int(bit) for bit in "11100001010110101110100010010011"]
    frame = np.r_[sync, np.zeros(16), interleaved.transpose(0, 2, 1).ravel()]
    # Each bit turns the carrier a quarter turn, one way or the other. The pulses are
    # root raised cosine with a roll-off of 0.4, 125 steps a symbol before the cut to 50 kS/s.
    symbols = np.exp(0.5j * np.pi * np.cumsum(np.tile(frame * 2 - 1, 7)))
    t = np.arange(-1500, 1501) / 125 + 1e-9
    pulse = np.sin(0.6 * np.pi * t) + 1.6 * t * np.cos(1.4 * np.pi * t)
    pulse /= np.pi * t * (1 - (1.6 * t) ** 2)
    steps = np.zeros(symbols.size * 125, complex)
    steps[::125] = symbols
    return (0.4 * fftconvolve(steps, pulse, "same")[::3]).astype("c8")


@pytest.fixture
def satframe(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    _tool(
        tmp_path,
        "satframe",
        f"""import errno, json, socket, sys
from pathlib import Path
assert sys.argv[1:] == ['inmarsat_aero_12']
assert Path('in.f32').stat().st_size == 8 * 350000
settings = json.loads((Path.home() / '.config/satdump/settings.json').read_text())
assert settings['satdump_general']['kepler_update_interval']['value'] == 'Never'
try:
    socket.socket()
except OSError as error:
    assert error.errno == errno.EPERM
else:
    raise AssertionError('the Aero adapter can open sockets')
Path('nested').mkdir()
Path('nested/frame.frm').write_bytes({(FIRST + b"!" + FIRST[1:] + SECOND[:-1])!r})
Path('next.frm').write_bytes({SECOND!r})
print('invented decoder log that must not escape')
""",
    )


def _listen_cli(tmp_path, monkeypatch, iq):
    monkeypatch.delenv("AIRSWEEPER_DMR_KEYRING", raising=False)
    write_scene(tmp_path / "recordings", "invented", iq, HZ, 50_000)
    db = tmp_path / "result.db"
    assert (
        cli.main(
            [
                "listen",
                "1500",
                "--mode",
                MODE,
                "--data",
                str(tmp_path),
                "--out",
                str(tmp_path / "out"),
                "--database",
                str(db),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as conn:
        [(protocol, passed, check, fields)] = conn.execute(
            "SELECT protocol,passed,check_kind,fields FROM messages"
        ).fetchall()
        assert not conn.execute("SELECT 1 FROM positions").fetchall()
    assert (protocol, passed, check) == (MODE, 1, "Aero signal unit CRC-16")
    decoded = json.loads(fields)["decoded"]
    assert set(decoded) == {"signal_units", "timing", "time_window_s"}
    assert decoded["timing"] == "window"
    return decoded["signal_units"]


@pytest.mark.skipif(sys.platform != "linux", reason="Aero uses the Linux offline sandbox")
def test_aero_cli_uses_file_adapter_and_saves_only_checked_units(
    satframe, tmp_path, monkeypatch, capsys
):
    assert cli.main(["listen", "modes"]) == 0
    supported = capsys.readouterr().out.split()
    assert MODE in supported and "inmarsat-aero-600" not in supported
    assert _listen_cli(tmp_path, monkeypatch, _wave()) == 2
    captured = capsys.readouterr()
    assert "invented decoder log" not in captured.out + captured.err


@pytest.mark.skipif(sys.platform != "linux", reason="Aero uses the Linux offline sandbox")
def test_aero_harvest_reader_resamples_a_tuned_cut(satframe, tmp_path):
    name = f"packet-{MODE}"
    assert tuple(readers.tools([name])) == ((name, "satframe", True),)
    iq = _wave()[::2].copy()
    meta = write_scene(tmp_path / "recordings", "invented", iq, HZ, 25_000)
    span = Span(0.0, 7.0)
    candidate = Candidate(0, HZ - 1_000, HZ + 1_000, HZ, 20, 0, 1, (span,))
    rows, _ = events.packets(meta, Channel(candidate, 25_000, iq, (span,), 1e-4), name, True)
    [(group, item)] = rows
    assert group == "messages" and item["passed"] and item["timing"] == "window"
    assert item["decoded"] == {"signal_units": 2, "timing": "window", "time_window_s": 7.0}


@pytest.mark.skipif(sys.platform != "linux", reason="Aero uses the Linux offline sandbox")
def test_aero_reports_missing_adapter_even_if_stock_satdump_is_present(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    _tool(tmp_path, "satdump", "raise AssertionError('stock SatDump is not the file adapter')")
    with pytest.raises(ReaderError, match="satframe, the file-only SatDump Aero adapter"):
        list(listen_space.read(np.zeros(50_000, "c8"), 50_000, MODE))


@pytest.mark.skipif(
    os.getenv("AIRSWEEPER_TEST_AERO_ADAPTER") != "1",
    reason="explicit check for the coordinator with the file-only SatDump adapter installed",
)
def test_real_adapter_on_invented_aero(tmp_path, monkeypatch):
    assert _listen_cli(tmp_path, monkeypatch, _wave()) > 0


def test_counts_only_complete_checked_units_from_a_file(tmp_path):
    frames = tmp_path / "invented.frm"
    damaged = b"!" + FIRST[1:]
    frames.write_bytes(FIRST + damaged + SECOND + SECOND[:-1])
    with frames.open("rb") as stream:
        assert count_signal_units(stream, bit_rate=1_200) == 2


def test_bad_alignment_is_not_a_scan_for_embedded_units():
    assert count_signal_units(BytesIO(b"!" + FIRST + SECOND), bit_rate=1_200) == 0


def test_invented_noise_is_not_checked_signalling():
    for seed in range(16):
        noise = np.random.default_rng(seed).bytes(12 * 24)
        assert count_signal_units(BytesIO(noise), bit_rate=1_200) == 0


def test_other_rates_are_not_supported():
    with pytest.raises(ValueError, match="only 1200 bit/s"):
        count_signal_units(BytesIO(FIRST), bit_rate=600)

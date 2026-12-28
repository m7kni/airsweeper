"""Invented QAM packet bursts through the reader and through both commands."""

import json
import sqlite3
from contextlib import closing
from typing import Any

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.harvest.decode import build
from airsweeper.listen_devices import packets
from airsweeper.listen_qam_packet import read
from airsweeper.synth import interference, qam_packet
from airsweeper.synth.scene import resample, write_scene

MODE = "qam-10000"
HZ = 457_000_000
RATE = qam_packet.RATE
EDGE = 6 / 10_000  # the generator leaves six empty symbols on either side
CODED: dict[str, Any] = {"data": 64}
PLAIN: dict[str, Any] = {"data": 64, "qam": True}
BROKEN: dict[str, Any] = {"data": 40, "fault": "parity"}
BURSTS = [(0.3, CODED), (1.1, PLAIN), (1.9, BROKEN), (2.5, {"data": 100})]


def _scene(bursts: list[tuple[float, dict[str, Any]]] = BURSTS, seconds=3.0, noise=0.002):
    """The samples, and the start and length in seconds of what is on the air."""
    rng = np.random.default_rng(7)
    iq = noise * (rng.standard_normal((round(seconds * RATE), 2)) @ [1, 1j])
    sent = []
    for at, options in bursts:
        wave = qam_packet.frame(rng, **options)
        first = round(at * RATE)
        iq[first : first + wave.size] += 0.3 * wave
        sent.append((first / RATE + EDGE, wave.size / RATE - 2 * EDGE))
    return iq.astype(np.complex64), sent


@pytest.mark.parametrize("rate", [25_000, 50_000])
def test_each_burst_has_its_own_time_and_length(rate):
    iq, sent = _scene()
    rows = list(read(resample(iq, RATE, rate), rate, MODE))
    assert [at for at, *_ in rows] == pytest.approx([at for at, _ in sent], abs=0.0005)
    assert [row["duration_s"] for *_, row in rows] == pytest.approx(
        [length for _, length in sent], abs=0.0008
    )
    assert [check for _, check, _ in rows] == ["BCH(127,71)", None, None, "BCH(127,71)"]


def test_the_length_is_measured_and_not_taken_from_the_header():
    iq, ((start, length),) = _scene([(0.3, CODED)], 1.0)
    quiet, _ = _scene([], 1.0)
    half = round((start + length / 2) * RATE)
    iq[half:] = quiet[half:]
    ((_, check, row),) = read(iq, RATE, MODE)
    assert check is None
    assert row["duration_s"] == pytest.approx(length / 2, abs=0.0015)
    # The header still asks for the whole burst, so its length is not believed.
    assert "length" not in row


def test_only_the_lengths_leave_the_reader():
    iq, _ = _scene()
    rows = [row for *_, row in read(iq, RATE, MODE)]
    measured = {"modulation", "symbol_rate", "duration_s", "offset_hz", "length"}
    assert set(rows[0]) == measured | {"data_bytes"} and rows[0]["data_bytes"] == 64
    assert set(rows[1]) == measured | {"certainty"} and rows[1]["certainty"] == "measured"


def test_a_burst_across_a_window_edge_is_read_once():
    places = [(0.98, CODED), (1.99, CODED), (9.97, CODED), (10.4, CODED)]
    iq, sent = _scene(places, 11.0)
    for rows in (list(read(iq, RATE, MODE)), list(packets(iq, RATE, MODE))):
        assert [row[0] for row in rows] == pytest.approx([at for at, _ in sent], abs=0.0005)
        assert all(row[1] for row in rows)


def test_noise_and_a_foreign_mode():
    iq, _ = _scene([], 5.0)
    assert not list(read(iq, RATE, MODE))
    with pytest.raises(ValueError, match="unknown QAM packet mode"):
        list(read(iq, RATE, "qam-20000"))


def test_rejected_carrier_peaks_only_shift_a_short_prefix(monkeypatch):
    from airsweeper import listen_qam_packet as reader

    carrier = interference.carrier(np.random.default_rng(41), 0.5)
    iq = resample(carrier, 48_000, reader.RATE)
    # A steady carrier resembles much of the training but fails the sync.
    assert len(reader._starts(iq.astype(np.complex128))) > 20
    exp = np.exp
    shifted = []

    def count(values):
        if np.ndim(values) == 1:
            shifted.append(np.size(values))
        return exp(values)

    monkeypatch.setattr(np, "exp", count)
    assert not list(read(iq, reader.RATE, MODE))
    # Allow 20 ms for training and header, well short of a whole frame.
    assert max(shifted, default=0) <= reader.RATE * 0.02


def _stored(path):
    with closing(sqlite3.connect(path)) as db:
        return [
            [json.loads(fields) for (fields,) in db.execute(query)]
            for query in (
                f"SELECT fields FROM messages WHERE protocol='{MODE}' AND passed=1 ORDER BY utc",
                f"SELECT fields FROM observations WHERE protocol='{MODE}' ORDER BY utc",
            )
        ]


@pytest.mark.parametrize("rate", [25_000, RATE])
def test_listen_keeps_checked_and_measured_bursts_apart(tmp_path, rate):
    """A recording just wide enough for the channel must not be passed over."""
    iq, _ = _scene()
    write_scene(
        tmp_path / "recordings",
        "test",
        resample(iq, RATE, rate),
        HZ,
        rate,
        usable_hz=rate * 7 // 10,
    )
    store = tmp_path / "store.db"
    args = ["listen", str(HZ / 1e6), "--mode", MODE, "--data", str(tmp_path)]
    args += ["--out", str(tmp_path / "out"), "--database", str(store), "--save-data"]
    assert main(args) == 0
    checked, measured = _stored(store)
    assert [row["decoded"]["data_bytes"] for row in checked] == [64, 100]
    assert [row["decoded"]["certainty"] for row in measured] == ["measured"] * 2


def test_harvest_gives_every_row_the_length_of_its_burst(tmp_path):
    iq, sent = _scene()
    write_scene(tmp_path / "recordings", "test", iq, HZ, RATE)
    channel = f"{HZ}:12500:packet-{MODE}"
    args = ["harvest", "--data", str(tmp_path), "--jobs", "1", "--retain", "--channel", channel]
    assert main([*args, str(tmp_path / "recordings")]) == 0
    checked, measured = _stored(tmp_path / "harvest.db")
    assert len(checked) == len(measured) == 2
    # Without a length of its own a row would last until the end of the cut.
    assert [row["duration_s"] for row in (checked[0], *measured, checked[1])] == pytest.approx(
        [length for _, length in sent], abs=0.0008
    )


def test_an_edit_of_the_reader_leaves_other_readers_alone(monkeypatch):
    from pathlib import Path

    names = (f"packet-{MODE}", "packet-fsk-2504", "packet-cc-50000", "observe", "listen-nfm")
    before = {name: build(name) for name in names}
    read_bytes = Path.read_bytes

    def edited(path):
        return read_bytes(path) + (b"#" if path.name == "listen_qam_packet.py" else b"")

    build.cache_clear()
    try:
        with monkeypatch.context() as patched:
            patched.setattr(Path, "read_bytes", edited)
            assert [name for name in names if build(name) != before[name]] == [names[0]]
    finally:
        build.cache_clear()

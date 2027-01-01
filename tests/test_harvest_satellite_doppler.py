"""Unplanned LEO satellite Doppler tolerance through planning and harvest."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import numpy as np

from airsweeper import listen_space
from airsweeper.cli import main
from airsweeper.harvest import planner, readers
from airsweeper.sigmf import Meta
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene


def test_orbcomm_doppler_scan_plan_and_harvest(tmp_path, monkeypatch, capsys):
    hz = 137_500_000
    centre = 137_530_000
    rate = 250_000
    seconds = 4.5
    drift = 6_000
    generator = generators()["orbcomm"]
    iq = mix(
        [Placement(generator, hz, 20.0, drift_hz=drift)],
        centre,
        rate,
        seconds,
        np.random.default_rng(5),
    )
    write_scene(tmp_path, "orb", iq, centre, rate)

    assert main(["cluster-plan", str(tmp_path)]) == 0
    entry = json.loads(capsys.readouterr().out)
    packet = [c for c in entry["channels"] if c.endswith(":packet-orbcomm")]
    assert len(packet) == 1
    tune_centre, tune_width, _ = packet[0].split(":")
    tune_centre, tune_width = int(tune_centre), int(tune_width)
    # Signal width 6500 Hz plus both signs of the 3500 Hz LEO allowance.
    assert tune_width >= 6500 + 2 * 3500

    peaks: list[float] = []

    def fake_read(iq, fs, mode, **context):
        assert mode == "orbcomm"
        chunk_size = fs // 4
        for start in range(0, len(iq) - chunk_size + 1, chunk_size):
            chunk = iq[start : start + chunk_size]
            spectrum = np.abs(np.fft.fftshift(np.fft.fft(chunk * np.hanning(len(chunk))))) ** 2
            frequencies = np.fft.fftshift(np.fft.fftfreq(len(chunk), 1 / fs))
            peaks.append(float(frequencies[int(np.argmax(spectrum))]))
        yield 0.5, "synthetic check", {"type": "orbcomm", "variant": "synthetic"}

    monkeypatch.setattr(listen_space, "read", fake_read)
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                packet[0],
                str(tmp_path / "orb.sigmf-meta"),
            ]
        )
        == 0
    )
    # The captured quarters still carry the drifting carrier at both extremes.
    assert abs(min(peaks) - (hz - tune_centre)) < 1500
    assert abs(max(peaks) - (hz + drift - tune_centre)) < 1500
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert db.execute("select state from work").fetchall() == [("done",)]
        assert (
            db.execute("select count(*) from messages where protocol='orbcomm'").fetchone()[0] >= 1
        )


def test_lrpt_doppler_scan_plan_and_harvest(tmp_path, monkeypatch, capsys):
    hz = 137_400_000
    centre = 137_500_000
    rate = 1_000_000
    generator = generators()["lrpt"]
    iq = mix(
        [Placement(generator, hz, 20.0, drift_hz=4_000)],
        centre,
        rate,
        4.0,
        np.random.default_rng(5),
    )
    write_scene(tmp_path, "lrpt", iq, centre, rate)

    assert main(["cluster-plan", str(tmp_path)]) == 0
    entry = json.loads(capsys.readouterr().out)
    packet = [c for c in entry["channels"] if c.endswith(":packet-lrpt")]
    assert len(packet) == 1
    width = int(packet[0].split(":")[1])
    # Weather signal width 90 kHz plus both signs of the 3500 Hz LEO allowance.
    assert width >= 90_000 + 2 * 3500

    seen = []

    def fake_read(iq, fs, mode, **context):
        seen.append((len(iq), fs, mode, context.get("use_picture_environment")))
        yield 0.5, "synthetic check", {"type": "lrpt", "variant": "meteor_m2-x_lrpt"}

    monkeypatch.setattr(listen_space, "read", fake_read)
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                packet[0],
                str(tmp_path / "lrpt.sigmf-meta"),
            ]
        )
        == 0
    )
    assert seen and seen[0][2] == "lrpt" and seen[0][3] is False
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert db.execute("select state from work").fetchall() == [("done",)]
        assert db.execute("select count(*) from messages where protocol='lrpt'").fetchone() == (1,)


def test_doppler_allowance_spares_geostationary_and_terrestrial_findings():
    def plan(kind, hz, width, rate):
        meta = Meta("test", "cf32_le", rate, hz, 0, "", "test")
        return planner._channels(
            meta,
            [(kind, hz, width, False, set(), False)],
            readers.selection(False),
            (),
            (),
            lambda _: None,
        )

    orbcomm = plan("orbcomm", 137_500_000, 8_000, 250_000)
    assert "137500000:15000:packet-orbcomm" in orbcomm
    lrpt = plan("lrpt", 137_500_000, 90_000, 1_000_000)
    assert "137500000:97000:packet-lrpt" in lrpt
    inmarsat = plan("inmarsat-c", 1_542_000_000, 4_000, 800_000)
    assert "1542000000:4000:packet-inmarsat-c" in inmarsat
    terrestrial = plan("acars", 131_525_000, 6_000, 100_000)
    assert "131525000:12500:packet-acars" in terrestrial

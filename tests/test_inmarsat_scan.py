"""Run the normal scan and plan on invented L-band signals, without reading any traffic."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import numpy as np
import pytest
from scipy import fft, signal

from airsweeper import cli
from airsweeper.model import Certainty
from airsweeper.sigmf import Reader, meta_path, read_meta
from airsweeper.storage import Folder
from airsweeper.survey import make_survey
from airsweeper.synth import satellite
from airsweeper.synth.base import Generator, random_bits, rrc_taps, shape, unit
from airsweeper.synth.scene import Placement, mix, write_scene

CENTRE = 1_542_089_000
CHANNEL = CENTRE + 149_219
RATE = 800_000
SECONDS = 14.0
STD_C = Generator("inmarsat-c", 12_000, 1_600, (0, 0), satellite.inmarsat_c)


def _raised_band(rng, seconds):
    noise = rng.standard_normal((round(seconds * 400_000), 2), np.float32)
    taps = signal.firwin(129, 110_000, fs=400_000).astype(np.float32)
    return unit(signal.oaconvolve(noise.view(np.complex64).ravel(), taps, mode="same"))


def _plain_bpsk(rng, seconds):
    symbols = 2.0 * random_bits(rng, round(seconds * 1200) + 1) - 1.0
    return unit(shape(symbols, 10, rrc_taps(10, 0.6))[: round(seconds * 12_000)])


def _carrier(_rng, seconds):
    return np.ones(round(seconds * 12_000), np.complex64)


RAISED = Placement(Generator("raised", 400_000, 220_000, (0, 0), _raised_band), CHANNEL, 7)
BPSK = Generator("random-bpsk", 12_000, 1_600, (0, 0), _plain_bpsk)
TONE = Generator("tone", 12_000, 200, (0, 0), _carrier)


def _scan(tmp_path, placements, seed, seconds=SECONDS):
    capture = tmp_path / "capture"
    folder = Folder(tmp_path / "scan")
    iq = mix(placements, CENTRE, RATE, seconds, np.random.default_rng(seed))
    write_scene(capture, "invented", iq, CENTRE, RATE)
    args = ["--data", str(folder.root)]
    assert cli.main(["import", *args, str(capture / "invented.sigmf-meta")]) == 0
    assert cli.main(["analyse", *args, "--once"]) == 0
    with closing(sqlite3.connect(folder.catalogue)) as db:
        assert db.execute("SELECT state FROM recording").fetchall() == [("done",)]
        assert db.execute("SELECT errors FROM analysis").fetchall() == [("[]",)]
        rows = db.execute(
            "SELECT centre_hz, high_hz-low_hz, certainty, inside "
            "FROM observation WHERE type = 'inmarsat-c'"
        ).fetchall()
        assert db.execute("SELECT COUNT(*) FROM content").fetchone() == (0,)
    return folder, rows


@pytest.mark.parametrize("raised", [False, True], ids=["missed", "merged"])
def test_weak_inmarsat_scan_plans_measured_channel(tmp_path, capsys, raised):
    if raised:
        placements = [Placement(STD_C, CHANNEL, 4.5), RAISED]
    else:
        # Centred between coarse survey bins, with no observation from the normal search.
        placements = [Placement(STD_C, CHANNEL, -4.0)]
    folder, rows = _scan(tmp_path, placements, seed=71)
    assert rows, "normal scan did not name the weak Inmarsat-C channel"
    [(centre, width, certainty, inside)] = rows
    assert abs(centre - CHANNEL) <= 500 and 1_000 <= width <= 8_000
    assert certainty == Certainty.MEASURED and not inside

    capsys.readouterr()
    assert cli.main(["cluster-plan", str(folder.catalogue)]) == 0
    channels = json.loads(capsys.readouterr().out)["channels"]
    assert [line for line in channels if line.endswith(":packet-inmarsat-c")] == [
        f"{centre}:{width}:packet-inmarsat-c"
    ]


@pytest.mark.parametrize("busy", [False, True], ids=["noise", "lookalikes"])
def test_weak_inmarsat_scan_rejects_other_signals(tmp_path, busy):
    placements = (
        [RAISED, Placement(BPSK, CHANNEL, 8), Placement(TONE, CENTRE - 169_350, 20)] if busy else []
    )
    _, rows = _scan(tmp_path, placements, seed=73)
    assert not rows


GRID_CHANNELS = (CENTRE + 106_810, CENTRE + 140_210)
LATE_CHANNEL = CENTRE + 192_850


def _crowd(rng, seconds):
    """Many distinct, stronger narrow lines, leaving room around the invented TDM carriers."""
    rate = 400_000
    count = round(rate * seconds)
    offsets = np.arange(-105_000, 106_000, 5_700)
    for hz in GRID_CHANNELS:
        offsets = offsets[np.abs(CHANNEL + offsets - hz) > 4_000]
    bins = np.rint(offsets * count / rate).astype(int)
    spectrum = np.zeros(count, np.complex64)
    spectrum[bins] = np.exp(2j * np.pi * rng.random(len(bins)))
    return unit(fft.ifft(spectrum, overwrite_x=True))


CROWD = Placement(Generator("crowd", 400_000, 220_000, (0, 0), _crowd), CHANNEL, 20)


@pytest.mark.parametrize("late", [False, True], ids=["crowded-offsets", "early-fade"])
def test_inmarsat_raster_scan_plans_all_usable_channels(tmp_path, capsys, late):
    if late:
        centres = (LATE_CHANNEL,)
        # The first fourteen seconds contain no usable framing, and the other carrier
        # is in the captured samples but beyond the declared usable passband.
        placements = [
            RAISED,
            Placement(STD_C, LATE_CHANNEL, 4.5, start_s=16),
            Placement(STD_C, CENTRE + 360_000, 20),
        ]
        seconds = 30
    else:
        centres = GRID_CHANNELS
        placements = [RAISED, CROWD, *(Placement(STD_C, hz, 5.0) for hz in centres)]
        seconds = SECONDS
    folder, rows = _scan(tmp_path, placements, seed=85, seconds=seconds)
    assert len(rows) == len(centres), "scan missed a usable Inmarsat-C raster carrier"
    for (centre, width, certainty, inside), expected in zip(sorted(rows), centres, strict=True):
        assert abs(centre - expected) <= 100 and 1_000 <= width <= 8_000
        assert certainty == Certainty.MEASURED and not inside

    capsys.readouterr()
    assert cli.main(["cluster-plan", str(folder.catalogue)]) == 0
    channels = json.loads(capsys.readouterr().out)["channels"]
    assert sorted(line for line in channels if line.endswith(":packet-inmarsat-c")) == sorted(
        f"{centre}:{width}:packet-inmarsat-c" for centre, width, _, _ in rows
    )


def test_inmarsat_raster_scan_persists_in_band_strength(tmp_path):
    # The channel straddles DC in the recording, and the adjacent tone is inside
    # the search cut but outside the channel whose strength is reported.
    hz = CENTRE + 210
    placements = [
        replace(RAISED, centre_hz=hz),
        Placement(STD_C, hz, 7),
        Placement(TONE, hz + 1_900, 17),
    ]
    folder, rows = _scan(tmp_path, placements, seed=97)
    [(centre, width, certainty, inside)] = rows
    assert abs(centre - hz) <= 100 and certainty == Certainty.MEASURED and not inside
    with closing(sqlite3.connect(folder.catalogue)) as db:
        [(peak_db, snr_db, origin)] = db.execute(
            "SELECT peak_db, snr_db, found FROM observation WHERE type = 'inmarsat-c'"
        ).fetchall()
    assert origin == "detector"

    meta = read_meta(meta_path(folder.recordings, "invented"))
    ref_rate = 8_000
    with Reader(folder.recordings, meta) as reader:
        survey = make_survey(reader, burst_map=False)
        iq = signal.resample_poly(reader.read(0, meta.samples), 1, RATE // ref_rate)
    # Independently measure the reported band on the archived IQ with a time-domain FIR.
    iq = iq * np.exp(-2j * np.pi * (centre - CENTRE) / ref_rate * np.arange(iq.size))
    taps = signal.firwin(4097, width / 2, fs=ref_rate)
    power = float(np.mean(np.abs(signal.fftconvolve(iq, taps, mode="valid")) ** 2))
    noise = width * survey.noise_density(centre - width / 2, centre + width / 2)
    assert peak_db == pytest.approx(10 * np.log10(power), abs=0.15), (
        "peak power includes energy outside the reported channel"
    )
    assert snr_db == pytest.approx(10 * np.log10(power / noise - 1), abs=0.2)

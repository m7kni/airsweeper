"""Synthetic narrow FM access and calling tones, without speech."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.listen.analogue import intervals
from airsweeper.synth import analogue, tones
from airsweeper.synth.base import fm
from airsweeper.synth.scene import mix, write_scene


@pytest.mark.parametrize("tone", ["dtmf", "ccir", "eea", "zvei"])
def test_tone_sequence(tmp_path, tone):
    if tone == "dtmf":
        audio = tones._dial(np.random.default_rng(9), "12#A")
        expected = "12#A"
    else:
        table, duration = {
            "zvei": (tones.ZVEI, 0.07),
            "ccir": (tones.CCIR, 0.1),
            "eea": (tones.EEA, 0.04),
        }[tone]
        audio = tones._five_tone("12234", table, duration)
        expected = "12234"
    iq = fm(1500 * np.pad(audio, 9600), 48000)
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "nfm",
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (0,)
    assert cli.main([*args, "--save-data"]) == 0
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT protocol,passed,fields FROM messages").fetchall()
    assert [(mode, passed, json.loads(raw)["decoded"]["digits"]) for mode, passed, raw in rows] == [
        (tone, None, expected)
    ]


@pytest.mark.parametrize("kind", ["ctcss", "ctcss120", "dcs"])
def test_release_before_squelch_crash(kind):
    rng = np.random.default_rng(7)
    samples = 2 * 48000
    release = 8640
    t = np.arange(samples + release) / 48000
    if kind.startswith("ctcss"):
        phase = 2 * np.pi * 103.5 * t
        phase[samples:] += np.pi if kind == "ctcss" else 2 * np.pi / 3
        audio = np.sin(phase)
    else:
        audio = np.r_[
            analogue.access_tone(rng, samples, "dcs"), np.sin(2 * np.pi * 134.4 * t[samples:])
        ]
    carrier = fm(380 * audio, 48000)
    crash = mix([], 0, 48000, 0.2, rng, noise_rms=0.1)
    [tx] = intervals(np.r_[carrier, crash], "nfm")
    assert abs(tx.stop - samples) < 1440


def test_steady_tone_and_discriminator_noise():
    t = np.arange(96000) / 48000
    [tx] = intervals(fm(380 * np.sin(2 * np.pi * 103.5 * t), 48000), "nfm")
    assert tx.stop == len(t)
    [drifting] = intervals(fm(380 * np.sin(2 * np.pi * 104.25 * t), 48000), "nfm")
    assert drifting.stop == len(t)
    # Constant envelope, but all the modulation is above the voice band.
    noisy = fm(1900 * np.sin(2 * np.pi * 4800 * t), 48000)
    assert not list(intervals(noisy, "nfm"))


def test_boundary_and_short_sequences(tmp_path):
    from airsweeper.listen import tones as reader
    from airsweeper.listen.recordings import Cut, utc

    cut = Cut(
        tmp_path / "demo",
        utc("2025-01-01T00:00:00Z"),
        48000,
        440000000,
        48000,
        "ci8",
        128,
        0,
        None,
        (),
    )
    rng = np.random.default_rng(3)
    audio = tones._dial(rng, "1213")
    iq = fm(1200 * np.pad(audio, (round(3.8 * 48000), 9600)), 48000)
    [item] = reader.messages(iq, cut, 440000000)
    assert item["decoded"]["digits"] == "1213"
    assert abs(item["sample_offset"] - 3.8 * 48000) < 960
    for short in (tones._dial(rng, "12"), tones._five_tone("1234", tones.EEA, 0.04)):
        assert not list(reader.messages(fm(1200 * np.pad(short, 9600), 48000), cut, 440000000))
    assert not list(reader.messages(mix([], 0, 48000, 2, rng, noise_rms=0.1), cut, 440000000))

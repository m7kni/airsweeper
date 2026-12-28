"""Shifted admission through the harvest reader, including both rate conversions."""

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.harvest import amateur_policy, events
from airsweeper.model import Candidate, Span
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene
from tests.test_listen import _tool


def _wspr(rate, offset):
    # WSJT-X WSPR physical layer: 162 continuous-phase symbols, 8192 audio
    # samples per symbol. Invent the four-tone sequence, not an on-air payload.
    symbols = np.random.default_rng(831).integers(4, size=162)
    edges = np.rint(np.arange(163) * rate * 8192 / 12000).astype(int)
    tones = np.repeat(symbols, np.diff(edges))
    burst = fm(offset + tones * (12000 / 8192), rate)
    return np.pad(burst, (rate, 119 * rate - len(burst)))


@pytest.mark.parametrize(
    "rate,shift", [(12000, 6000), (25000, 10000), (48000, 19200), (50000, 20000)]
)
@pytest.mark.parametrize("native", [8000, 11025, 12000, 16000])
def test_control_images(rate, shift, native):
    from scipy.signal import resample_poly

    # Pilot inside the reader band and witness outside it. The latter must
    # survive translation. Neither the pilot nor its images may follow it.
    iq = fm(np.full(rate, 1500.0), rate) + fm(np.full(rate, 800.0 - shift), rate)
    hz = 144144000
    times = (Span(0, 1),)
    candidate = Candidate(0, hz - 3000, hz + 3000, hz, 40, 0, 1, times)
    channel = Channel(candidate, rate, iq, times, 0)
    mode = {8000: "psk63", 11025: "thor11", 12000: "jt65", 16000: "thor56"}[native]
    levels = []

    def decode(part):
        work = resample_poly(part.iq, 48000, part.rate_hz)
        audio = resample_poly(work, native, 48000)
        levels.append(audio)
        yield "observations", {"text": "GENERATED"}

    assert amateur_policy.screen(mode, hz, "detector", channel, decode) == ([], "shifted-control")
    original, control = levels
    assert abs(np.fft.fft(original)[1500]) > 0.9 * native
    witness = fm(np.full(rate, 800.0), rate)
    expected = resample_poly(resample_poly(witness, 48000, rate), native, 48000)
    # Compare the spectrum: the frequency shift can change the initial phase.
    residual = abs(np.fft.fft(control)) - abs(np.fft.fft(expected))
    assert abs(residual).max() < native * 1e-6


@pytest.mark.parametrize("other", [False, True])
def test_wspr_control(tmp_path, monkeypatch, other):
    rate, hz = 25000, 28124600
    iq = _wspr(rate, 1500)
    if other:
        # A second, independently readable copy in the off-centre band must veto it.
        iq += _wspr(rate, 1500 - 10000)
    meta = write_scene(tmp_path, "sample", iq, hz, rate)
    times = (Span(0, 120),)
    candidate = Candidate(0, hz - 6000, hz + 6000, hz, 40, 0, 1, times)
    channel = Channel(candidate, rate, iq, times, 0)

    # Stand in only for the external program. Recover the known symbols from
    # the actual WAV, so neither silence nor an unrelated strong line passes.
    monkeypatch.setenv("PATH", str(tmp_path))
    _tool(
        tmp_path,
        "wsprd",
        """import sys, wave
import numpy as np
with wave.open(sys.argv[-1]) as wav:
    wav.setpos(12000)
    audio = np.frombuffer(wav.readframes(162 * 8192), '<i2').reshape(162, 8192)
power = abs(np.fft.rfft(audio)[:, 1024:1028])
expected = np.random.default_rng(831).integers(4, size=162)
if (power.argmax(axis=1) == expected).sum() > 145:
    print('0000 10 0.0 28.126100 0 0A0XX AA00 7')
""",
    )

    def decode(part):
        return events.voice(meta, part, "wspr", tmp_path, tmp_path / "sample.sigmf-meta")

    rows, refusal = amateur_policy.screen("wspr", hz, "band-plan", channel, decode)
    if other:
        assert (rows, refusal) == ([], "shifted-control")
    else:
        assert refusal is None
        [(kind, row)] = rows
        assert kind == "observations"
        assert row["decoded"]["text"] == "0A0XX AA00 7"
        assert row["admission_reason"] == "band-plan"

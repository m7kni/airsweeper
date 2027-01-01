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


@pytest.mark.parametrize("rate", [12000, 25000, 48000, 50000])
@pytest.mark.parametrize("mode", ["psk63", "jt65"])
def test_shifted_copy_does_not_wipe_decodes(rate, mode):
    iq = fm(np.full(rate, 1500.0), rate) + fm(np.full(rate, -8500.0), rate)
    hz = 144144000
    times = (Span(0, 1),)
    candidate = Candidate(0, hz - 3000, hz + 3000, hz, 40, 0, 1, times)
    channel = Channel(candidate, rate, iq, times, 0)
    calls = []

    def decode(part):
        calls.append(part)
        yield "observations", {"text": "GENERATED"}

    rows, refusal = amateur_policy.screen(mode, hz, "detector", channel, decode)
    assert refusal is None
    assert len(calls) == 1
    [(kind, row)] = rows
    assert kind == "observations"
    assert row["text"] == "GENERATED" and row["admission_reason"] == "detector"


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
    assert refusal is None
    texts = [row["decoded"]["text"] for kind, row in rows if kind == "observations"]
    assert "0A0XX AA00 7" in texts
    assert all(row["admission_reason"] == "band-plan" for _, row in rows)

"""Sweep channel rate contract, using invented recordings only."""

import numpy as np
import pytest

from airsweeper import diagnostics, listen_pulses, sweep_rates
from airsweeper.channel import Channeliser
from airsweeper.detectors import detectors
from airsweeper.examine import Examiner
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.sigmf import Reader
from airsweeper.survey import make_survey
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.trial import examine_iq


def test_sweep_keeps_a_short_packet_seen_as_split_tones():
    # One packet in four seconds of tilted noise. The survey resolves the
    # centre and outer tones separately, not the whole modulated width.
    gen = generators()["fsk-length-30k"]
    placed = Placement(gen, 433500000, 12, 2, 0.1)
    iq = mix([placed], 433450000, 250000, 4, np.random.default_rng(13))
    centred = iq * np.exp(-2j * np.pi * 0.2 * np.arange(iq.size))
    (row,) = listen_pulses.read(centred, 250000, "fsk-30000")
    assert row[2]["certainty"] == "measured"

    observed = examine_iq(iq, 433450000, 250000, ["burst-formats"])
    middle = [o for o in observed if abs(o.candidate.centre_hz - 433500000) < 8000]
    assert middle and all(o.examined and not o.inside for o in middle)
    assert all(not f.error for o in middle for f in o.findings)
    assert any(o.named.type == "fsk-length-30k" for o in middle), "sweep lost a readable packet"
    assert all(o.named.certainty <= Certainty.MEASURED for o in middle)


# Independent low-end cases: (admitted width, minimum usable input rate).
# Include the narrower wants() boundary where it precedes the type's width.
CASES = {
    "alternation": (45000, 200000),
    "ax25-1200": (4000, 5801),
    "ax25-9600": (5000, 11521),
    "broadcast-fm": (55000, 120000),
    "burst-formats": (15000, 100000),
    "cc50": (40000, 125000),
    "dmr-short-lc": (10000, 12500),
    "dsc-vhf": (5000, 5801),
    "fast-pair": (60000, 200000),
    "lj1200": (10000, 12500),
    "lrpt": (50000, 200000),
    "packet-fec": (3500, 19200),
    "pocsag": (4000, 12000),
    "polled-fsk": (12000, 50000),
    "qam-packet": (4000, 16000),
    "radio-mic": (30000, 80000),
    "srd": (40000, 125000),
    "telemetry": (1500, 16000),
    "tetra": (13000, 39600),
}


def test_every_sweep_consumer_has_a_rate_case_or_uses_the_native_cut():
    # New consumers must opt into an explicit check or justify using the
    # native channel. Slice readers control their own tuning, not this bank.
    native = {
        "acars",
        "ais",
        "am-voice",
        "beacon-406",
        "carrier",
        "cw",
        "dsc-mf",
        "dtmf",
        "ermes",
        "flex",
        "fourfsk",
        "ft8",
        "gsm",
        "ils",
        "inmarsat-c",
        "iridium",
        "lora",
        "nfm-voice",
        "psk31",
        "rtty",
        "sample-clock",
        "selcall",
        "sigfox",
        "sondes",
        "ssb-voice",
        "sstv",
        "trunking",
        "vdl2",
    }
    channels = {d.name: d for d in detectors() if d.scope == "channel"}
    assert channels.keys() == native | CASES.keys()
    for name in native:
        assert not sweep_rates.minimum_rate(channels[name]), name


@pytest.mark.parametrize("name", CASES)
def test_reader_gets_its_minimum_without_changing_other_readers(tmp_path, name):
    width, minimum = CASES[name]
    centre = 137500000 if name == "lrpt" else 864000000
    spans = (Span(0, 0.012 if name == "burst-formats" else 1),)
    c = Candidate(1, centre - width // 2, centre + width // 2, centre, 20, 25, 1, spans)
    reader = next(d for d in detectors() if d.name == name)
    assert reader.wants(c)
    required, refused = sweep_rates.plan([c], [reader], 500000)
    assert not refused
    # Check the actual filtered cut, not just the grid arithmetic.
    noise = mix([], centre, 500000, 1, np.random.default_rng(19))
    meta = write_scene(tmp_path, "noise", noise, centre, 500000)
    with Reader(tmp_path, meta) as source:
        bank = Channeliser(source, make_survey(source))
        (original,) = bank.run([c])
        (cut,) = bank.run([c], requirements=required)
    assert cut.rate_hz == original.rate_hz
    np.testing.assert_array_equal(cut.iq, original.iq)
    delivered = sweep_rates.for_reader(reader, cut)
    assert delivered is not None
    if name == "burst-formats":
        # The multi-format reader gets both views so that it can keep the
        # low-rate pulse and slow FSK paths on their original samples.
        assert delivered is cut and delivered.faster is not None
        delivered = delivered.faster
    assert delivered.rate_hz >= minimum
    assert (cut.faster is not None) == (original.rate_hz < minimum)
    # A source just below the floor cannot be repaired by upsampling.
    assert sweep_rates.plan([c], [reader], minimum - 1) == ({}, {c.id})


def test_rate_refusal_is_not_silence(tmp_path, monkeypatch):
    gen = generators()["fsk-length-30k"]
    placed = Placement(gen, 433500000, 17, 2, 0.1)
    iq = mix([placed], 433500000, 80000, 4, np.random.default_rng(13))
    meta = write_scene(tmp_path, "slow", iq, 433500000, 80000)
    events = []
    monkeypatch.setattr(diagnostics, "log", lambda event, reason: events.append((event, reason)))
    with Reader(tmp_path, meta) as source:
        result = Examiner(source, only=["burst-formats"]).run()
    assert result.not_examined == 1 and not result.errors
    assert ("skip", "SampleRateError") in events
    assert any(not o.examined and not o.inside for o in result.observations)

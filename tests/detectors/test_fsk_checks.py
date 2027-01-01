"""Synthetic checked packets through sweep, listen and packet discovery."""

from dataclasses import replace

import numpy as np
import pytest
from scipy import signal

from airsweeper import listen_devices, listen_fields
from airsweeper.detectors.srd import SplitShortRange
from airsweeper.examine import Examiner
from airsweeper.model import Candidate, Certainty, Evidence, Finding, Span, overlap_s
from airsweeper.sigmf import Reader
from airsweeper.synth import generators
from airsweeper.synth.fsk_checks import RATE, packet
from airsweeper.synth.scene import Placement, write_scene
from tests.harness import analyse, assert_named, evidence, one

CASES = [
    ("fsk-24100", 24100, 128, "0x9ad3", "sum8+crc16-cms"),
    ("fsk-9600-crc8", 9600, 128, "0x2dd4", "crc8-0x07"),
    ("manchester-15625-crc10", 15625, 91, "0x54cd", "crc10-0x08f"),
    ("manchester-16000-crc8", 16000, 56, "0x4c", "crc8-0x1d"),
]


@pytest.mark.parametrize(("mode", "baud", "size", "sync", "check"), CASES)
def test_sweep(mode, baud, size, sync, check):
    observed = assert_named(
        mode,
        Certainty.DECODED,
        snr_db=15,
        detectors=[mode] if baud == 24100 else ["srd-split", "fsk-checks"],
    )
    hit = evidence(observed, mode)
    assert hit and hit.certainty == Certainty.DECODED
    assert not hit.content
    assert hit.facts == {
        "symbol_rate": baud,
        "frame_bits": size,
        "sync": sync,
        "check": check,
    }


@pytest.mark.parametrize(("mode", "baud", "size", "sync", "check"), CASES)
@pytest.mark.parametrize("rate", [100000, 250000])
def test_channel(mode, baud, size, sync, check, rate):
    def cut(bad):
        wave = packet(np.random.default_rng(12), baud, bad=bad)
        x = signal.resample_poly(np.pad(wave, 10000), rate, RATE)
        return x if rate == 100000 or baud == 16000 else x.conj()

    x = cut(False)
    [(delay, passed, row, *_)] = listen_devices.packets(x, rate, mode)
    assert delay == pytest.approx(0.05, abs=0.002)
    assert passed == check
    assert row["frame_bits"] == size and row["sync"] == sync
    assert row["symbol_rate"] == baud
    assert row["certainty"] == "decoded"
    assert row["content"]
    if baud == 24100:
        assert row["content"] == np.random.default_rng(12).bytes(13).hex()
    assert list(listen_fields.packets(x, rate, mode)) == [(delay, passed, row)]
    assert not list(listen_devices.packets(cut(True), rate, mode))
    assert not list(listen_devices.packets(x[: round(0.054 * rate)], rate, mode))


@pytest.mark.parametrize("focused", [False, True], ids=["full", "focused"])
@pytest.mark.parametrize(
    ("mode", "rate", "seed"),
    [
        ("fsk-24100", 2_000_000, 200),
        ("fsk-9600-crc8", 2_400_000, 143),
        ("fsk-9600-crc8", 2_400_000, 201),
    ],
)
def test_tone_lobes_belong_to_the_checked_signal(mode, rate, seed, focused):
    # In the first two scenes the survey sees the whole channel on only some bursts.
    detectors = [mode] if mode == "fsk-24100" else ["srd-split", "fsk-checks"]
    hit, rows = one(mode, 15, rate_hz=rate, seed=seed, detectors=detectors if focused else None)
    assert hit and hit.named.type == mode and hit.named.certainty == Certainty.DECODED
    owner = hit.candidate
    nearby = [
        row
        for row in rows
        if row.named.type is None and owner.low_hz <= row.candidate.centre_hz <= owner.high_hz
    ]
    assert nearby and all(row.inside for row in nearby), "unaccounted FSK tone lobes"


@pytest.mark.parametrize("focused", [False, True], ids=["full", "focused"])
def test_same_checked_fsk_packet_is_not_listed_twice(focused):
    mode = "fsk-9600-crc8"
    hit, rows = one(mode, 15, seed=143, detectors=["srd-split", "fsk-checks"] if focused else None)
    assert hit and hit.named.type == mode and hit.named.certainty == Certainty.DECODED
    assert [r for r in rows if r.named.type == mode and not r.inside] == [hit], (
        "same checked FSK packet listed twice"
    )
    assert not any(f.evidence and f.evidence.content for r in rows for f in r.findings)


@pytest.mark.parametrize(
    ("onset", "word", "independent", "hidden"),
    [
        (0.12, "01", False, {1}),
        (0.16, "01", False, set()),  # a repeat with the same word
        (0.12, "02", False, set()),  # a different frame
        (0.12, "01", True, set()),  # independent checked evidence on the same patch
    ],
)
def test_paired_fsk_neighbours_keep_distinct_proof(tmp_path, onset, word, independent, hidden):
    recovered = Candidate(0, -40_000, 40_000, 0, 17, -30, 0.2, (Span(0.1, 0.2),), "detector")
    survey = replace(recovered, id=1, spans=(Span(0.11, 0.19),), origin="burst")
    paired = Evidence("fsk-9600-crc8", Certainty.DECODED)
    findings = {0: [Finding("srd-split", 1, paired)], 1: [Finding("fsk-checks", 1, paired)]}
    if independent:
        findings[1].append(Finding("dmr-short-lc", 1, Evidence("dmr-short-lc", Certainty.DECODED)))
    meta = write_scene(tmp_path, "scene", np.zeros(1000, np.complex64), 0, RATE)
    with Reader(tmp_path, meta) as reader:
        examiner = Examiner(reader, only=[])
        checks = {0: (0.12, ("01",)), 1: (onset, (word,))}
        assert examiner._paired_duplicates([recovered, survey], findings, checks, set()) == hidden


@pytest.mark.parametrize("coincident", [False, True], ids=["separate", "shared"])
def test_whole_candidate_must_cover_the_shared_burst(coincident):
    early, shared, late = Span(0.1, 0.12), Span(0.3, 0.34), Span(0.5, 0.52)
    left = Candidate(0, -40_000, -20_000, -30_000, 15, -30, 0.06, (early, shared))
    right = Candidate(1, 20_000, 40_000, 30_000, 15, -30, 0.06, (shared, late))
    wide_spans = (shared,) if coincident else (early, late)
    wide = Candidate(2, -40_000, 40_000, 0, 15, -30, 0.04, wide_spans)
    joined = list(SplitShortRange._joined((left, right, wide)))
    if coincident:
        assert not joined
    else:
        assert [(c.low_hz, c.high_hz) for c, _, _ in joined] == [(-40_000, 40_000)], (
            "whole candidate vetoed a pair without covering its shared burst"
        )


@pytest.mark.parametrize("focused", [False, True], ids=["full", "focused"])
def test_independent_signal_inside_a_checked_burst(focused):
    waves = generators()
    rows = analyse(
        [
            Placement(waves["fsk-24100"], 435_100_000, 18),
            Placement(waves["dmr-short-lc"], 435_112_000, 12),
        ],
        435_000_000,
        1,
        seed=200,
        rate_hz=2_000_000,
        detectors=["fsk-24100", "dmr-short-lc"] if focused else None,
    )
    owner = next(row.candidate for row in rows if row.named.type == "fsk-24100")
    other = next(row for row in rows if row.named.type == "dmr-short-lc")
    assert owner.low_hz <= other.candidate.centre_hz <= owner.high_hz
    assert overlap_s(owner.spans, other.candidate.spans)
    assert other.named.certainty == Certainty.DECODED and not other.inside


def test_long_frame_across_listen_window():
    wave = packet(np.random.default_rng(41), 16000, long=True)
    x = np.pad(wave, (RATE - 1000, 10000))
    [(delay, check, row, *_)] = listen_devices.packets(x, RATE, "manchester-16000-crc8")
    assert delay == pytest.approx(0.995, abs=0.002)
    assert check == "crc8-0x1d"
    assert len(bytes.fromhex(row.pop("content"))) == 14
    assert len(bytes.fromhex(row.pop("frame_hex"))) == 16
    assert row == {
        "sync": "0xb3",
        "frame_bits": 128,
        "symbol_rate": 16000,
        "certainty": "decoded",
        "check": "crc8-0x1d",
    }


@pytest.mark.parametrize(("mode", "baud", "size", "sync", "check"), CASES)
def test_framing_required_despite_intact_check(mode, baud, size, sync, check):
    wave = packet(np.random.default_rng(17), baud)
    if baud in (9600, 24100):
        # Leave the sync and checked octets intact, but cut the training short.
        wave = wave[round((16 if baud == 24100 else 50) * RATE / baud) :]
    else:
        # Keep all protected bits and remove the closing Manchester violation.
        wave = wave[: -round((2 if baud == 15625 else 4) * RATE / baud)]
    assert not list(listen_devices.packets(np.pad(wave, 10000), RATE, mode))


def test_wrong_sum_with_valid_radio_crc():
    wave = packet(np.random.default_rng(42), 24100, bad_sum=True)
    assert not list(listen_devices.packets(np.pad(wave, 10000), RATE, "fsk-24100"))

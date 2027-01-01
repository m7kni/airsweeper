"""Structural matches are observations even on a clean channel."""

import numpy as np
import pytest

from airsweeper import listen_pulses
from airsweeper.synth import polled_fsk, pulses, srd


@pytest.mark.parametrize("bits", [24, 36, 0, 128])
def test_observations(bits):
    rng = np.random.default_rng(7)
    if bits == 128:
        mode = "fsk-2504"
        gen = next(g for g in srd.GENERATORS if g.type == mode)
        rate = int(gen.rate_hz)
        x = gen.make(rng, 1.0)
    elif bits:
        mode = "repeated-ppm"
        x, rate = pulses.ppm(rng, bits, 3)
        assert not list(listen_pulses.read(pulses.ppm(rng, bits, 2)[0], rate, mode))
    else:
        mode = "fsk-30000"
        x, rate = pulses.fsk(rng, 25)
        assert not list(listen_pulses.read(pulses.fsk(rng, 28)[0], rate, mode))
    noise = 0.001 * (rng.normal(size=len(x)) + 1j * rng.normal(size=len(x)))
    rows = list(listen_pulses.read(x + noise, rate, mode))
    assert rows
    for t, check, row in rows:
        assert t >= 0
        if mode == "fsk-30000":
            assert check == "CRC-8/MAXIM-DOW"
            assert row["length"] == 25 and len(bytes.fromhex(row["frame_hex"])) == 26
            assert len(bytes.fromhex(row["payload_hex"])) == 23
            assert row["frame_hex"][4:-2] == row["payload_hex"]
            continue
        assert check is None and row["certainty"] == "measured"
        assert row["partial_decode"]["reason"] in {"no_check", "repeat_only"}
        assert "frame_hex" in row["decoded"]
        assert row["decoded"]["frame_bits"] == (bits or 25)
        if mode == "repeated-ppm":
            assert row["decoded"]["row_bits"] == bits
    assert not list(listen_pulses.read(noise, rate, mode))
    assert not list(
        listen_pulses.read(x * np.exp(2j * np.pi * 0.455 * np.arange(len(x))) + noise, rate, mode)
    )


def test_polled_calls_across_reader_windows():
    x = polled_fsk.polls(np.random.default_rng(3), 3.2)
    # The second of these calls straddles the end of the reader's first window.
    calls = list(listen_pulses.read(x, polled_fsk.RATE, "polled-20000"))
    shift = round((1.007 - calls[1][0]) * polled_fsk.RATE)
    moved = np.r_[np.zeros(max(0, shift), "c8"), x[max(0, -shift) :]]
    rows = list(listen_pulses.read(moved, polled_fsk.RATE, "polled-20000"))
    assert len(calls) == len(rows) >= 4
    assert [r[0] - c[0] for r, c in zip(rows, calls, strict=True)] == pytest.approx(
        [shift / polled_fsk.RATE] * len(rows), abs=0.0005
    )
    assert all(r[1] is None for r in rows)
    partial = [r[2] for r in rows if "partial_decode" in r[2]]
    assert partial and all(
        row["decoded"]["frame_bits"] == 114
        and len(bytes.fromhex(row["decoded"]["frame_hex"])) == 15
        and row["partial_decode"]["reason"] == "repeat_only"
        for row in partial
    )
    assert all(
        (row["decoded"]["frame_bits"] if "partial_decode" in row else row["frame_bits"]) == 114
        for row in (r[2] for r in rows)
    )
    # Without a length of its own, the harvest would take a call to last until the end of its cut.
    assert [r[2].get("duration_s") for r in rows] == pytest.approx([0.013] * len(rows))
    blanks = [
        row["decoded"]["blank"] if "partial_decode" in row else row["blank"]
        for row in (r[2] for r in rows)
    ]
    assert blanks[:4] == [True, True, True, False]


def test_pattern_below_another_burst():
    gen = next(g for g in srd.GENERATORS if g.type == "fsk-2504")
    x = gen.make(np.random.default_rng(7), 1.0)
    rate = int(gen.rate_hz)
    mixture = np.concatenate([np.full(rate // 100, 100 + 0j), np.zeros(rate // 100), x])
    rows = list(listen_pulses.read(mixture, rate, "fsk-2504"))
    assert rows
    assert all(t >= 0.02 and check is None for t, check, _ in rows)


def test_ppm_train_crossing_a_second_is_counted_once():
    rng = np.random.default_rng(3)
    train, rate = pulses.ppm(rng, 36, 12)
    start = round(0.65 * rate)
    iq = np.pad(train, (start, rate))
    [(delay, check, row)] = listen_pulses.read(iq, rate, "repeated-ppm")
    assert delay == pytest.approx(0.67, abs=0.001)
    assert check is None and row["decoded"]["row_bits"] == 36
    assert row["partial_decode"]["reason"] == "repeat_only"
    assert len(bytes.fromhex(row["decoded"]["frame_hex"])) == 5


def test_ppm_corroborated_word_survives_a_later_row():
    rng = np.random.default_rng(1)
    word = 0x123456789
    train, rate = pulses.ppm(rng, 36, 3, word=word)
    different, _ = pulses.ppm(rng, 36, 1, word=0x987654321)
    constant, _ = pulses.ppm(rng, 36, 1, word=(1 << 36) - 1)
    expected = (
        np.packbits(np.array([int(bit) for bit in f"{word:036b}"], dtype=np.uint8)).tobytes().hex()
    )
    # A different valid row and a constant row that is skipped must neither
    # replace the repeated word at the train end nor at the cut end.
    for suffix in (different, constant):
        [(_, check, row)] = listen_pulses.read(
            np.concatenate([train, suffix]), rate, "repeated-ppm"
        )
        assert check is None and row["partial_decode"]["reason"] == "repeat_only"
        assert row["decoded"]["frame_hex"] == expected


def test_ppm_distinct_corroborated_words_in_one_train_are_kept():
    rng = np.random.default_rng(5)
    first = 0x123456789
    second = 0x987654321
    left, rate = pulses.ppm(rng, 36, 3, word=first)
    right, _ = pulses.ppm(rng, 36, 3, word=second)
    # Remove the generator padding so the two trains meet without a quiet gap.
    iq = np.pad(np.concatenate([left[5000:-5000], right[5000:-5000]]), 5000)
    rows = list(listen_pulses.read(iq, rate, "repeated-ppm"))
    assert len(rows) == 2
    assert [row["decoded"]["frame_hex"] for _, _, row in rows] == [
        np.packbits(np.array([int(bit) for bit in f"{word:036b}"], dtype=np.uint8)).tobytes().hex()
        for word in (first, second)
    ]
    assert all(row["partial_decode"]["reason"] == "repeat_only" for _, _, row in rows)


@pytest.mark.parametrize("carrier", [0.0, 0.5])
def test_quiet_gap_keeps_both_ppm_trains(carrier):
    separate, rate = pulses.ppm(np.random.default_rng(4), 36, 4)
    iq = np.pad(np.concatenate((separate, separate)), (round(0.8 * rate), rate)) + carrier
    rows = list(listen_pulses.read(iq, rate, "repeated-ppm"))
    assert [r[0] for r in rows] == pytest.approx([0.82, 0.82 + len(separate) / rate], abs=0.001)

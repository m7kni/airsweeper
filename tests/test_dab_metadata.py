"""Checked public names through the offline IQ reader, using invented Mode I signals."""

from itertools import cycle

import numpy as np
import pytest

from airsweeper import dab_fic
from airsweeper import listen_dab_metadata as reader
from airsweeper.synth import dab_metadata as example
from airsweeper.synth import ofdm
from airsweeper.synth.base import IQ, Bits


def _samples(monkeypatch: pytest.MonkeyPatch, groups=example.FIGS, bad=()) -> IQ:
    encode = ofdm._fib
    blocks = cycle(enumerate(groups))

    def fib(_: list[int]) -> Bits:
        index, figs = next(blocks)
        bits = encode(list(figs))
        if index in bad:
            bits[-1] ^= 1
        return bits

    with monkeypatch.context() as patch:
        patch.setattr(ofdm, "_fib", fib)
        return ofdm.dab(np.random.default_rng(13), 0.2)


def _read(samples: IQ):
    return list(reader.read(samples, 2_048_000, "dab-metadata"))


def test_checked_names_are_offline_only(monkeypatch: pytest.MonkeyPatch) -> None:
    samples = _samples(monkeypatch)
    first, second, *_ = _read(samples)
    assert second[0] - first[0] == pytest.approx(0.096)
    assert reader.read_dab_broadcast(samples[:209471]) == first[2]
    assert (
        first[1:]
        == second[1:]
        == (
            "FIB CRC",
            {
                "eid": 0xF0F1,
                "ensemble_label": "TEST ENSEMBLE",
                "service_labels": ["TEST ONE", "TEST TWO"],
            },
        )
    )
    assert dab_fic.read(samples) == {
        "fic_blocks": 12,
        "ensemble_label": "present",
        "service_labels": 2,
    }
    start = round(first[0] * 2_048_000)
    assert _read(samples[start : start + 12864]) == [(0.0, *first[1:])]
    assert not _read(samples[start : start + 12863])


def test_crc_is_per_block(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _read(_samples(monkeypatch, bad=(1,)))
    assert rows and all(fields["service_labels"] == ["TEST TWO"] for _, _, fields in rows)
    assert not _read(_samples(monkeypatch, bad=(0,)))
    assert not _read(_samples(monkeypatch, bad=(0, 1, 2)))


@pytest.mark.parametrize(
    "service", [b"\x35\x09", b"\x35\x04", b"\x35\x31", b"\x34\x01", b"\x75\x01", b"\x35\x71"]
)
def test_only_local_supported_labels(monkeypatch: pytest.MonkeyPatch, service: bytes) -> None:
    other = example.ENSEMBLE.replace(b"\xf0\xf1", b"\xf0\xf2")
    groups = (
        example.INFO + other,
        service + example.PROGRAMME[2:],
        example.DATA.replace(b"TWO", b"T\x00O"),
    )
    rows = _read(_samples(monkeypatch, groups))
    assert rows and all(fields == {"eid": 0xF0F1} for _, _, fields in rows)


def test_unicode_and_invalid_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    invalid = example.UTF8.replace(b"\xc3", b"\xff")
    rows = _read(_samples(monkeypatch, (example.INFO, example.UTF8, example.UCS2, invalid)))
    assert rows and all(
        fields == {"eid": 0xF0F1, "service_labels": ["TEST É", "TEST Ω"]} for _, _, fields in rows
    )


def test_no_ambiguous_ensemble(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not _read(_samples(monkeypatch, (*example.FIGS, example.INFO.replace(b"\xf1", b"\xf2"))))


def test_no_signal_or_wrong_mode() -> None:
    samples = np.zeros(200000, np.complex64)
    assert not _read(samples)
    with pytest.raises(ValueError, match="dab-metadata"):
        list(reader.read(samples, 2_048_000, "dab-cli"))
    with pytest.raises(ValueError, match="2048000"):
        list(reader.read(samples, 48000, "dab-metadata"))

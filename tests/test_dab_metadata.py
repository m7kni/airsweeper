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


def _plain(fields):
    assert fields.get("frame_hex") and fields["frame_hex"] == fields["frame_hex"].lower()
    return {k: v for k, v in fields.items() if k != "frame_hex"}


def _read(samples: IQ):
    return list(reader.read(samples, 2_048_000, "dab-metadata"))


def test_checked_names_are_offline_only(monkeypatch: pytest.MonkeyPatch) -> None:
    samples = _samples(monkeypatch)
    first, second, *_ = _read(samples)
    assert second[0] - first[0] == pytest.approx(0.096)
    assert reader.read_dab_broadcast(samples[:209471]) == first[2]
    assert first[0] == second[0] == 0.0 or first[0] != second[0]
    assert first[1] == second[1] == "FIB CRC" and _plain(first[2]) == _plain(second[2]) == {
        "eid": 0xF0F1,
        "ensemble_label": "TEST ENSEMBLE",
        "service_labels": ["TEST ONE", "TEST TWO"],
        "fic_blocks": 12,
        "services": [
            {"id": 0x1234, "labels": ["TEST ONE"]},
            {"id": 0x10203040, "labels": ["TEST TWO"]},
        ],
    }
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
    assert rows and all(
        _plain(fields) == {"eid": 0xF0F1, "fic_blocks": 12} for _, _, fields in rows
    )


def test_unicode_and_invalid_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    invalid = example.UTF8.replace(b"\xc3", b"\xff")
    rows = _read(_samples(monkeypatch, (example.INFO, example.UTF8, example.UCS2, invalid)))
    assert rows and all(
        _plain(fields)
        == {
            "eid": 0xF0F1,
            "service_labels": ["TEST É", "TEST Ω"],
            "fic_blocks": 12,
            "services": [
                {"id": 0x1234, "labels": ["TEST É"]},
                {"id": 0x1235, "labels": ["TEST Ω"]},
            ],
        }
        for _, _, fields in rows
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


def test_fig_0_2_0_9_0_13_and_0_18_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    # FIG 0/2: service 0x1234, one MSC component type 5 on subchannel 17.
    fig_0_2 = b"\x07\x02\x12\x34\x01\x05\x46"
    # FIG 0/9: LTO +1 half hour, ECC 0xE1, international table 0, extended ECC for 0x1234.
    fig_0_9 = b"\x08\x09\x82\xe1\x00\x40\xe2\x12\x34"
    # FIG 0/13: user application type 0x123 with two data bytes on component 1.
    fig_0_13 = b"\x08\x0d\x12\x34\x11\x24\x62\xab\xcd"
    # FIG 0/18: announcement support flags and clusters 3 and 7.
    fig_0_18 = b"\x08\x12\x12\x34\x01\x02\x02\x03\x07"
    assert list(dab_fic.services(fig_0_2[2:])) == [
        {
            "service_id": 0x1234,
            "data_service": False,
            "ca_id": 0,
            "components": [
                {
                    "transport": 0,
                    "primary": True,
                    "ca": False,
                    "type": 5,
                    "subchannel_id": 17,
                }
            ],
        }
    ]
    assert dab_fic.country_lto(fig_0_9[2:]) == {
        "ecc": 0xE1,
        "lto_half_hours": 2,
        "international_table": 0,
        "service_ecc": [{"service_id": 0x1234, "ecc": 0xE2}],
    }
    assert list(dab_fic.user_applications(fig_0_13[2:])) == [
        {
            "service_id": 0x1234,
            "component": 1,
            "applications": [{"type": 0x123, "data": "abcd"}],
        }
    ]
    assert list(dab_fic.announcements(fig_0_18[2:])) == [
        {"service_id": 0x1234, "flags": 0x0102, "clusters": [3, 7]}
    ]
    groups = (*example.FIGS, fig_0_2, fig_0_9, fig_0_13, fig_0_18)
    rows = _read(_samples(monkeypatch, groups))
    assert rows and all(
        fields["service_components"]
        == [
            {
                "service_id": 0x1234,
                "data_service": False,
                "ca_id": 0,
                "components": [
                    {
                        "transport": 0,
                        "primary": True,
                        "ca": False,
                        "type": 5,
                        "subchannel_id": 17,
                    }
                ],
            }
        ]
        and fields["ecc"] == 0xE1
        and fields["lto_half_hours"] == 2
        and fields["international_table"] == 0
        and fields["service_ecc"] == [{"service_id": 0x1234, "ecc": 0xE2}]
        and fields["user_applications"]
        == [
            {
                "service_id": 0x1234,
                "component": 1,
                "applications": [{"type": 0x123, "data": "abcd"}],
            }
        ]
        and fields["announcements"] == [{"service_id": 0x1234, "flags": 0x0102, "clusters": [3, 7]}]
        for _, _, fields in rows
    )


def test_current_and_next_fig_0_1_are_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    # Subchannel 1: current short-form table index 5, next index 7, other ensemble index 9.
    current = b"\x04\x01\x04\x10\x05"
    next_config = b"\x04\x81\x04\x20\x07"
    other_ensemble = b"\x04\x41\x04\x30\x09"
    groups = (*example.FIGS, current, next_config, other_ensemble)
    rows = _read(_samples(monkeypatch, groups))
    assert rows and all(
        fields["subchannels"] == [{"id": 1, "start_cu": 16, "table_index": 5}]
        for _, _, fields in rows
    )

"""The installed FLEX_NEXT contract, selected explicitly by just image-test."""

import numpy as np
import pytest

from airsweeper import listen_paging
from airsweeper.decoder_programs import find
from airsweeper.synth import paging
from airsweeper.synth.base import fm
from airsweeper.synth.scene import mix
from tests.test_listen_native_paging import RATE, _flex, _pack


def _clear_alpha(text, *, fragment=3, more=False, number=0, signature_text=None):
    chars = [*map(ord, text)]
    if fragment == 3:
        chars.insert(0, ~sum(map(ord, signature_text or text)) & 127)
    chars.extend([3] * (-len(chars) % 3))
    body = [_pack(chars[i : i + 3], 7) for i in range(0, len(chars), 3)]
    header = (number << 13) | (fragment << 11) | (int(more) << 10)
    total = sum(sum(value >> k & 255 for k in (0, 8, 16)) for value in [header, *body])
    return header | (~total & 1023), body


def _legacy_flex_signal():
    """Invented long and two-part short pages, each with an exact phase check."""

    def make_frame(frame, words):
        filler = [0, 0x1FFFFF] * 44
        rows = np.stack([paging._flex_word(word) for word in (words + filler)[:88]])
        bits = rows.reshape(11, 8, 32).transpose(0, 2, 1).reshape(-1)
        sync = paging._flex_frame(np.random.default_rng(1), 0x78F3, 2, frame)
        return np.r_[sync[: round(0.115 * RATE)], paging._hold((2.0 * bits - 1) * 4800, 1600)]

    header, words = _clear_alpha("LONG SAMPLE")
    long = make_frame(
        17,
        [
            paging._flex_sum(3 << 10),
            10,
            0x1FFFFE,
            paging._flex_sum(5 << 4 | 5 << 7 | (1 + len(words)) << 14),
            header,
            *words,
        ],
    )

    def short(frame, text, *, fragment, more):
        header, words = _clear_alpha(
            text, fragment=fragment, more=more, number=7, signature_text="PART ONE PART TWO"
        )
        return make_frame(
            frame,
            [
                paging._flex_sum(2 << 10),
                0x8000 + 41,
                paging._flex_sum(5 << 4 | 3 << 7 | (1 + len(words)) << 14),
                header,
                *words,
            ],
        )

    frames = [
        long,
        short(18, "PART ONE ", fragment=3, more=True),
        short(19, "PART TWO", fragment=0, more=False),
    ]
    return np.pad(fm(np.concatenate(frames), RATE), RATE // 4)


@pytest.fixture(scope="module", autouse=True)
def installed_flex():
    assert find("multimon-ng") == "/opt/decoders/bin/multimon-ng", (
        "image-test: the bundled multimon-ng launcher must be selected"
    )


@pytest.mark.parametrize("lead", [0, 28])
def test_flex_preserves_legacy_checked_pages(lead):
    """A multipart crossing the DSP chunk must reach one uninterrupted decoder."""
    wave = _legacy_flex_signal()
    if lead:
        wave = np.r_[mix([], 0, RATE, lead, np.random.default_rng(4), noise_rms=0.01), wave]
    rows, counts = listen_paging.read(wave, RATE, "flex")
    actual = [(data.get("address"), data.get("text")) for _, check, data in rows if check]
    assert ("0002101258", "LONG SAMPLE") in actual, "checked long FLEX page was lost"
    assert actual == [
        ("0002101258", "LONG SAMPLE"),
        ("0000000041", "PART ONE "),
        ("0000000041", "PART ONE PART TWO"),
    ], "checked multipart FLEX page was lost"
    assert [t - lead for t, _, _ in rows] == pytest.approx([0.28, 2.155, 4.03], abs=0.001)
    assert all(
        check == "multimon-ng BCH" and data["time_basis"] == "frame" for _, check, data in rows
    )
    assert rows[0][2]["service"] == "L" and rows[2][2]["flags"].endswith(".SIG+")
    assert counts == (264, 0)
    extended, _ = listen_paging.read_with_partials(wave, RATE, "flex")
    assert extended == rows


def test_flex_legacy_corrections_and_native_tone_without_duplicate_pages():
    rows, counts = listen_paging.read(_flex(0x78F3, damage=9, errors=2), RATE, "flex")
    assert [(check, item["type"], item["text"]) for _, check, item in rows] == [
        ("multimon-ng BCH", "ALN", "PHASE0 TAIL"),
        ("multimon-ng BCH", "NUM", "1234"),
        ("BCH and header checksums", "TON", ""),
    ]
    assert {(d["phase_corrected_words"], d["phase_corrected_bits"]) for _, _, d in rows} == {(1, 2)}
    assert counts == (88, 0)


def test_flex_legacy_tool_does_not_publish_opaque_payload():
    rows, _ = listen_paging.read_with_partials(_flex(0x78F3, protected=True), RATE, "flex")
    assert [(item["type"], item["text"]) for _, _, item in rows] == [("NUM", "1234"), ("TON", "")]
    assert all(check is not None for _, check, _ in rows)

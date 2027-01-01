"""Invented clear FLEX pages and a POCSAG near miss through the packet boundary."""

import os
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from airsweeper import listen_paging
from airsweeper.channel import Channel
from airsweeper.harvest.events import packet_events, packets
from airsweeper.listen_metadata import normalise
from airsweeper.model import Candidate, Span
from airsweeper.sigmf import Meta
from airsweeper.synth import paging
from airsweeper.synth.base import fm
from airsweeper.synth.scene import mix

RATE = paging.RATE
MODES = {
    0x78F3: (1600, 2, "A"),
    0x84E7: (3200, 2, "AC"),
    0x4F97: (1600, 4, "AC"),
    0x215F: (3200, 4, "ABCD"),
}


def _pack(chars, width):
    return sum(int(c) << (width * i) for i, c in enumerate(chars))


def _phase(phase, damage, protected, errors):
    # BIW, three short addresses, three vectors, then disjoint payloads.
    addresses = [0x8000 + 37 + 4 * phase + i for i in range(3)]
    alpha = f"PHASE{phase} TAIL"
    signature = ~sum(map(ord, alpha)) & 127
    chars = [signature, *map(ord, alpha)]
    chars.extend([3] * (-len(chars) % 3))
    groups = [_pack(chars[i : i + 3], 7) for i in range(0, len(chars), 3)]
    hdr = 3 << 11
    total = sum(sum(value >> k & 255 for k in (0, 8, 16)) for value in [hdr, *groups])
    start_num = 8 + len(groups)
    numeric = _pack([phase + 1, 2, 3, 4], 4) << 2
    total_num = (numeric & 255) + (numeric >> 8)
    total_num &= 255
    k = ~((total_num & 63) + (total_num >> 6)) & 63
    values = [
        paging._flex_sum(4 << 10),
        *addresses,
        paging._flex_sum((0 if protected else 5) << 4 | 7 << 7 | (len(groups) + 1) << 14),
        paging._flex_sum(3 << 4 | start_num << 7 | (k & 15) << 17),
        paging._flex_sum(2 << 4 | 0xCCC << 9),
        hdr | (~total & 1023),
        *groups,
        numeric | (k >> 4),
    ]
    words = np.stack([paging._flex_word(value) for value in values + [0] * (88 - len(values))])
    if damage is not None:
        words[damage, :errors] ^= 1
    return words.reshape(11, 8, 32).transpose(0, 2, 1).reshape(-1)


def _flex(code, *, damage=None, protected=False, inverted=False, errors=3):
    baud, levels, phases = MODES[code]
    wave = paging._flex_frame(np.random.default_rng(1), code, 2, 17)
    head = wave[: round(0.115 * RATE)]  # syncs and FIW, before interleaved data
    columns = [_phase(i, damage if i == 0 else None, protected, errors) for i in range(len(phases))]
    if levels == 2:
        data = (np.stack(columns, axis=1).reshape(-1) * 2.0 - 1) * 4800
    else:
        sign = np.stack(columns[::2], axis=1).reshape(-1) * 2.0 - 1
        magnitude = np.where(np.stack(columns[1::2], axis=1).reshape(-1), 1600, 4800)
        data = sign * magnitude
    iq = np.pad(fm(np.r_[head, paging._hold(data, baud)], RATE), RATE // 4)
    return iq.conj() if inverted else iq


def _clear_alpha(text, *, fragment=3, more=False, number=0, signature_text=None):
    chars = [*map(ord, text)]
    if fragment == 3:
        chars.insert(0, ~sum(map(ord, signature_text or text)) & 127)
    chars.extend([3] * (-len(chars) % 3))
    body = [_pack(chars[i : i + 3], 7) for i in range(0, len(chars), 3)]
    header = (number << 13) | (fragment << 11) | (int(more) << 10)
    total = sum(sum(value >> k & 255 for k in (0, 8, 16)) for value in [header, *body])
    return header | (~total & 1023), body


def legacy_flex_signal():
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


@pytest.fixture
def installed_flex(monkeypatch):
    if not (executable := os.environ.get("AIRSWEEPER_TEST_FLEX")):
        pytest.skip("set AIRSWEEPER_TEST_FLEX to the FLEX_NEXT launcher for this proof")
    path = Path(executable)
    assert path.is_absolute() and path.name == "multimon-ng" and path.is_file()
    monkeypatch.setenv("PATH", str(path.parent))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(path.parent))


@pytest.mark.parametrize("lead", [0, 28])
def test_flex_preserves_legacy_checked_pages(installed_flex, lead):
    """A multipart crossing the DSP chunk must reach one uninterrupted decoder."""
    wave = legacy_flex_signal()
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


def test_flex_legacy_corrections_and_native_tone_without_duplicate_pages(installed_flex):
    rows, counts = listen_paging.read(_flex(0x78F3, damage=9, errors=2), RATE, "flex")
    assert [(check, item["type"], item["text"]) for _, check, item in rows] == [
        ("multimon-ng BCH", "ALN", "PHASE0 TAIL"),
        ("multimon-ng BCH", "NUM", "1234"),
        ("BCH and header checksums", "TON", ""),
    ]
    assert {(d["phase_corrected_words"], d["phase_corrected_bits"]) for _, _, d in rows} == {(1, 2)}
    assert counts == (88, 0)


def test_flex_legacy_tool_does_not_publish_opaque_payload(installed_flex):
    rows, _ = listen_paging.read_with_partials(_flex(0x78F3, protected=True), RATE, "flex")
    assert [(item["type"], item["text"]) for _, _, item in rows] == [("NUM", "1234"), ("TON", "")]
    assert all(check is not None for _, check, _ in rows)


def _capture(iq):
    intervals = (Span(0, len(iq) / RATE),)
    centre = 100_000
    candidate = Candidate(0, centre - 9000, centre + 9000, centre, 20, 24, 1, intervals)
    channel = Channel(candidate, RATE, iq, intervals, 0)
    meta = Meta(
        "scene",
        "cf32_le",
        RATE,
        centre,
        iq.size,
        datetime(2000, 1, 1, tzinfo=UTC).isoformat(),
        "scene",
    )
    return meta, channel


@pytest.mark.parametrize("code", MODES, ids=["1600-2", "3200-2", "3200-4", "6400-4"])
@pytest.mark.parametrize("inverted", [False, True])
def test_packet_flex_is_native(code, inverted, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    meta, channel = _capture(_flex(code, inverted=inverted))
    try:
        output, _ = packets(meta, channel, "packet-flex", True)
    except ValueError as error:
        pytest.fail(
            f"packet-flex could not read an invented frame with no external executable: {error}"
        )
    baud, levels, phases = MODES[code]
    assert all(kind == "messages" and item["passed"] is True for kind, item in output)
    assert {
        (d["routing"], int(d["address"]), d["type"], d["text"].rstrip())
        for _, item in output
        if (d := item["decoded"])
    } == {
        (f"02.017.{phase}", 37 + 4 * i + j, kind, text)
        for i, phase in enumerate(phases)
        for j, (kind, text) in enumerate(
            (("ALN", f"PHASE{i} TAIL"), ("NUM", f"{i + 1}234"), ("TON", ""))
        )
    }
    assert all(
        item["sample_offset"] == pytest.approx(0.28 * RATE, abs=RATE / 1600) for _, item in output
    )
    assert {(item["decoded"]["speed"], item["decoded"]["levels"]) for _, item in output} == {
        (baud * (levels // 2), levels)
    }


def test_flex_repeated_route_keeps_both_frame_onsets(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    wave = _flex(0x78F3)[RATE // 4 : -RATE // 4]
    meta, channel = _capture(np.pad(np.tile(wave, 2), RATE // 4))
    output, _ = packets(meta, channel, "packet-flex", True)
    onsets = [
        item["sample_offset"] / RATE for _, item in output if item["decoded"]["type"] == "ALN"
    ]
    assert onsets == pytest.approx([0.28, 0.28 + 1.875], abs=1 / 1600)


@pytest.mark.parametrize("errors", [1, 2])
def test_flex_reports_checked_word_corrections(errors, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    iq = _flex(0x78F3, damage=9, errors=errors)
    rows, counts = listen_paging.read_with_partials(iq, RATE, "flex")
    assert counts == (88, 0)
    assert [data["text"] for _, check, data in rows if check] == ["PHASE0 TAIL", "1234", ""]
    assert {
        (data["phase_corrected_words"], data["phase_corrected_bits"]) for _, _, data in rows
    } == {(1, errors)}


def test_flex_optional_tool_failure_keeps_native_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    iq = _flex(0x78F3)
    native = listen_paging.read(iq, RATE, "flex")
    broken = tmp_path / "multimon-ng"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o700)
    assert listen_paging.read(iq, RATE, "flex") == native


def _with_partials(iq, mode, retain=True):
    meta, channel = _capture(iq)
    read = getattr(listen_paging, "read_with_partials", listen_paging.read)
    rows, _ = read(iq, RATE, mode)
    return packet_events(meta, channel, f"packet-{mode}", retain, rows)


@pytest.mark.parametrize("damage", [1, 4, 9])
def test_flex_erasure_is_local(damage, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    iq = _flex(0x78F3, damage=damage)
    output = _with_partials(iq, "flex")
    assert {r["decoded"]["type"] for _, r in output if r["passed"]} == {"NUM", "TON"}
    [row] = [r for _, r in output if "partial_decode" in r]
    checked = normalise(row, "flex", "messages")
    assert checked["passed"] is False and checked["certainty"] == "measured"
    assert checked["partial_decode"]["reason"] == "check_failed"
    assert not {"text", "address", "position", "parties", "measurements"} & checked.keys()
    if damage == 9:
        assert checked["decoded"]["text"] == "PH   0 TAIL"
    else:
        assert "text" not in checked["decoded"]
    assert all("partial_decode" not in r for _, r in _with_partials(iq, "flex", retain=False))


def test_flex_secure_vector_never_produces_a_partial_or_text(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    output = _with_partials(_flex(0x78F3, damage=9, protected=True), "flex")
    assert {item["decoded"]["type"] for _, item in output} == {"NUM", "TON"}
    assert all(item["passed"] is True for _, item in output)


def test_pocsag_near_miss_is_a_partial_not_a_checked_message():
    iq = np.pad(paging.adjacent_pages(address_errors=1, text_errors=3), RATE // 4)
    output = _with_partials(iq, "pocsag")
    assert [item["passed"] for _, item in output] == [True, True, False]
    item = normalise(output[-1][1], "pocsag", "messages")
    assert item.get("partial_decode", {}).get("reason") == "check_failed"
    assert item["certainty"] == "measured" and item["check"] is None
    assert item["decoded"]["text"] is None  # a failed word can change the recipient
    assert not {"text", "address", "parties", "measurements"} & item.keys()
    assert len(_with_partials(iq, "pocsag", retain=False)) == 2


@pytest.mark.parametrize("mode", ["flex", "pocsag"])
def test_partial_paging_writer(tmp_path, mode):
    import json

    from airsweeper import listen_search, listen_store

    iq = _flex(0x78F3, damage=9) if mode == "flex" else paging.adjacent_pages(text_errors=3)
    events = _with_partials(iq, mode)
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, events)
        [loaded] = [
            row for row in listen_search._rows(db, "messages") if json.loads(row[10])["passed"] == 0
        ]
    body, detail = map(json.loads, loaded[10:12])
    assert loaded[6] == "frame" and body["text"] is None and body["latitude"] is None
    assert body["longitude"] is None and body["check_kind"] is None
    assert detail["partial_decode"]["reason"] == "check_failed"
    assert (
        not {"address", "text", "parties", "measurements", "latitude", "longitude"} & detail.keys()
    )
    assert detail["decoded"]["text"] == ("PH   0 TAIL" if mode == "flex" else None)

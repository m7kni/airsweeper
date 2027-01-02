"""Invented clear FLEX pages and a POCSAG near miss through the packet boundary."""

import subprocess
from datetime import UTC, datetime

import numpy as np
import pytest

from airsweeper import listen_paging
from airsweeper.channel import Channel
from airsweeper.harvest.events import packet_events, packets
from airsweeper.listen_metadata import normalise
from airsweeper.listen_readers import ReaderError
from airsweeper.model import Candidate, Span
from airsweeper.sigmf import Meta
from airsweeper.synth import paging
from airsweeper.synth.base import fm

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


def _alpha_header(text, *, fragment=3, more=False, number=0, signature_text=None):
    chars = [*map(ord, text)]
    if fragment == 3:
        chars.insert(0, ~sum(map(ord, signature_text or text)) & 127)
    chars.extend([3] * (-len(chars) % 3))
    body = [_pack(chars[i : i + 3], 7) for i in range(0, len(chars), 3)]
    header = (number << 13) | (fragment << 11) | (int(more) << 10)
    total = sum(sum(value >> k & 255 for k in (0, 8, 16)) for value in [header, *body])
    return header | (~total & 1023), body


def _frame_wave(words, *, code=0x78F3, cycle=2, frame=17):
    baud, levels, _ = MODES[code]
    wave = paging._flex_frame(np.random.default_rng(1), code, cycle, frame)
    head = wave[: round(0.115 * RATE)]
    rows = np.stack([paging._flex_word(word) for word in (words + [0] * (88 - len(words)))[:88]])
    bits = rows.reshape(11, 8, 32).transpose(0, 2, 1).reshape(-1)
    assert levels == 2
    data = (bits.astype(float) * 2 - 1) * 4800
    return fm(np.r_[head, paging._hold(data, baud)], RATE)


def _frame(words, **kwargs):
    return np.pad(_frame_wave(words, **kwargs), RATE // 4)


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


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_flex_saved_events_retry_selected_tool(tmp_path, monkeypatch, retain, failure):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    iq = _flex(0x78F3)
    meta, channel = _capture(iq)
    native = listen_paging.read(iq, RATE, "flex")
    expected = packets(meta, channel, "packet-flex", retain)
    assert len(expected[0]) == 3 and all(row["passed"] is True for _, row in expected[0])
    tool = tmp_path / "multimon-ng"
    tool.write_text("#!/bin/sh\nexit 1\n")
    tool.chmod(0o700)

    def fail(cmd, **kwargs):
        assert kwargs["executable"] == str(tool)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 1)
        raise subprocess.CalledProcessError(2, cmd)

    with monkeypatch.context() as failing:
        failing.setattr(subprocess, "run", fail)
        assert listen_paging.read(iq, RATE, "flex") == native
        with pytest.raises(ReaderError, match="multimon-ng failed to read the channel"):
            packets(meta, channel, "packet-flex", retain)

    def recover(cmd, **kwargs):
        assert kwargs["executable"] == str(tool)
        return subprocess.CompletedProcess(cmd, 0, b"")

    monkeypatch.setattr(subprocess, "run", recover)
    assert packets(meta, channel, "packet-flex", retain) == expected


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
    words = item["decoded"]["words"]
    assert len(words) == 2 and len(words[0]) == 8 and words[1] is None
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


def test_flex_native_long_address_and_multipart(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    header, body = _alpha_header("INVENTED LONG")
    long_words = [
        paging._flex_sum(3 << 10),
        10,
        0x1FFFFE,
        paging._flex_sum(5 << 4 | 5 << 7 | (1 + len(body)) << 14),
        header,
        *body,
    ]
    long_iq = _frame(long_words, frame=17)
    rows, _ = listen_paging.read(long_iq, RATE, "flex")
    [row] = [row for _, _, row in rows if row.get("text") == "INVENTED LONG"]
    assert (row["address"], row["service"], row["type"]) == ("0002101258", "L", "ALN")
    assert row["frame_hex"]

    first_header, first_body = _alpha_header(
        "PART ONE ", fragment=3, more=True, number=7, signature_text="PART ONE PART TWO"
    )
    second_header, second_body = _alpha_header(
        "PART TWO", fragment=0, more=False, number=7, signature_text="PART ONE PART TWO"
    )
    short = lambda frame, header, body: [
        paging._flex_sum(2 << 10),
        0x8000 + 41,
        paging._flex_sum(5 << 4 | 3 << 7 | (1 + len(body)) << 14),
        header,
        *body,
    ]
    wave = np.r_[
        _frame_wave(short(18, first_header, first_body), frame=18),
        _frame_wave(short(19, second_header, second_body), frame=19),
    ]
    iq = np.pad(wave, RATE // 4)
    rows, _ = listen_paging.read(iq, RATE, "flex")
    multipart = [row for _, _, row in rows if row.get("text") == "PART ONE PART TWO"]
    assert len(multipart) == 1
    assert (multipart[0]["address"], multipart[0]["service"], multipart[0]["flags"]) == (
        "0000000041",
        "S",
        "C",
    )
    assert multipart[0]["frame_hex"]


def test_flex_failed_replacement_fragment_discards_saved_page():
    fragments = {}
    address = 0x8000 + 41

    def page(header, body, *, damage=None):
        words = [
            paging._flex_sum(2 << 10),
            address,
            paging._flex_sum(5 << 4 | 3 << 7 | (1 + len(body)) << 14),
            header,
            *body,
        ]
        if damage is not None:
            words[damage] = None
        return list(listen_paging._flex_pages(words, {"routing": "02.017.A"}, fragments=fragments))

    old_header, old_body = _alpha_header("OLD ", fragment=3, more=True, number=7)
    assert page(old_header, old_body) == []
    assert len(fragments) == 1

    bad_header, bad_body = _alpha_header("NEW ", fragment=3, more=True, number=7)
    assert page(bad_header, bad_body, damage=4) == []
    assert fragments == {}

    end_header, end_body = _alpha_header("END", fragment=0, more=False, number=7)
    assert page(end_header, end_body) == []


def test_flex_damaged_continuation_invalidates_saved_multipart_page():
    fragments = {}
    address = 0x8000 + 41

    def page(header, body, *, damage=None, routing="02.017.A"):
        words = [
            paging._flex_sum(2 << 10),
            address,
            paging._flex_sum(5 << 4 | 3 << 7 | (1 + len(body)) << 14),
            header,
            *body,
        ]
        if damage is not None:
            words[damage] = None
        return list(listen_paging._flex_pages(words, {"routing": routing}, fragments=fragments))

    start_header, start_body = _alpha_header(
        "HEAD ", fragment=3, more=True, number=9, signature_text="HEAD END"
    )
    for fragment in range(3):
        fragments.clear()
        assert page(start_header, start_body) == []
        for prior in range(fragment):
            prior_header, prior_body = _alpha_header(
                f"MID{prior} ", fragment=prior, more=True, number=9
            )
            assert page(prior_header, prior_body) == []
        assert len(fragments) == 1

        mid_header, mid_body = _alpha_header(
            f"BAD{fragment} ", fragment=fragment, more=True, number=9
        )
        assert page(mid_header, mid_body, damage=4) == []
        assert fragments == {}

        end_header, end_body = _alpha_header("END", fragment=fragment, more=False, number=9)
        assert page(end_header, end_body) == []

    # Replay the review finding end to end: damaged continuations 0, 1 and 2
    # cannot wrap the sequence number and let final fragment 0 complete HEAD END.
    fragments.clear()
    assert page(start_header, start_body) == []
    for fragment in range(3):
        mid_header, mid_body = _alpha_header(
            f"BAD{fragment} ", fragment=fragment, more=True, number=9
        )
        assert page(mid_header, mid_body, damage=4) == []
    assert fragments == {}
    end_header, end_body = _alpha_header("END", fragment=0, more=False, number=9)
    assert page(end_header, end_body) == []


def test_flex_valid_same_phase_multipart_still_reassembles():
    fragments = {}
    address = 0x8000 + 41

    def page(header, body, routing):
        words = [
            paging._flex_sum(2 << 10),
            address,
            paging._flex_sum(5 << 4 | 3 << 7 | (1 + len(body)) << 14),
            header,
            *body,
        ]
        return list(listen_paging._flex_pages(words, {"routing": routing}, fragments=fragments))

    first_header, first_body = _alpha_header(
        "PART ONE ", fragment=3, more=True, number=10, signature_text="PART ONE PART TWO"
    )
    second_header, second_body = _alpha_header("PART TWO", fragment=0, more=False, number=10)
    assert page(first_header, first_body, "02.017.A") == []
    [item] = page(second_header, second_body, "02.018.A")
    assert (item["text"], item["flags"]) == ("PART ONE PART TWO", "C")
    assert fragments == {}


def test_flex_multipart_keys_include_phase():
    address = 0x8000 + 41

    def page(header, body, routing, fragments):
        words = [
            paging._flex_sum(2 << 10),
            address,
            paging._flex_sum(5 << 4 | 3 << 7 | (1 + len(body)) << 14),
            header,
            *body,
        ]
        return list(listen_paging._flex_pages(words, {"routing": routing}, fragments=fragments))

    old_header, old_body = _alpha_header("OLD ", fragment=3, more=True, number=7)
    end_header, end_body = _alpha_header("END", fragment=0, more=False, number=7)
    mixed = {}
    assert page(old_header, old_body, "02.017.A", mixed) == []
    assert page(end_header, end_body, "02.017.C", mixed) == []
    assert len(mixed) == 1

    first_header, first_body = _alpha_header(
        "PART ONE ", fragment=3, more=True, number=8, signature_text="PART ONE PART TWO"
    )
    second_header, second_body = _alpha_header(
        "PART TWO", fragment=0, more=False, number=8, signature_text="PART ONE PART TWO"
    )
    same_phase = {}
    assert page(first_header, first_body, "02.018.A", same_phase) == []
    [item] = page(second_header, second_body, "02.019.A", same_phase)
    assert (item["text"], item["flags"]) == ("PART ONE PART TWO", "C")


def test_flex_native_instruction_and_hex_vectors(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    words = [0] * 88
    words[0] = paging._flex_sum(3 << 10)
    words[1], words[2] = 0x8000 + 5, 0x8000 + 7
    words[3] = paging._flex_sum(1 << 4 | 42 << 10 | 3 << 17)
    start = 5
    words[4] = paging._flex_sum(6 << 4 | start << 7 | 3 << 14)
    words[start] = 3 << 13 | 1 << 15
    words[start + 1] = 0
    words[start + 2] = 1 << 19
    rows, _ = listen_paging.read(_frame(words), RATE, "flex")
    by_type = {row["type"]: row for _, _, row in rows}
    assert by_type["INS"]["text"] == "K.GRP slot=3 deliver_frame=42"
    assert by_type["HEX"]["text"] == "00008"
    assert by_type["INS"]["frame_hex"] and by_type["HEX"]["frame_hex"]


def _short_numeric(digits):
    vector = 2 << 4
    for offset, digit in zip((9, 13, 17), digits, strict=True):
        vector |= digit << offset
    return paging._flex_sum(vector)


def test_flex_erased_address_short_vectors_are_not_checked():
    biw = paging._flex_sum(2 << 10)
    vectors = (
        _short_numeric((3, 2, 1)),
        paging._flex_sum(1 << 4 | 42 << 10 | 3 << 17),
    )
    for vector in vectors:
        words: list[int | None] = [0] * 88
        words[0], words[1], words[2] = biw, None, vector
        [item] = list(listen_paging._flex_pages(words, {"routing": "02.017.A"}))
        assert item["_reason"] == "check_failed"
        assert not {"type", "text", "flags"} & item.keys()


def test_flex_checked_address_short_numeric_succeeds():
    words: list[int | None] = [0] * 88
    words[0] = paging._flex_sum(2 << 10)
    words[1] = 0x8000 + 5
    words[2] = _short_numeric((3, 2, 1))
    [item] = list(listen_paging._flex_pages(words, {"routing": "02.017.A"}))
    assert (item["address"], item["type"], item["text"], item["flags"]) == (
        "0000000005",
        "NUM",
        "321",
        "K",
    )
    assert "_reason" not in item


def _numbered_numeric_words(payload):
    words: list[int | None] = [0] * 88
    words[0] = paging._flex_sum(2 << 10)
    words[1] = 0x8000 + 5
    words[2] = paging._flex_sum(7 << 4 | 5 << 7)  # kind 7, start=5, count=1
    words[5] = payload
    return words


def test_flex_numbered_numeric_special_display_is_not_checked():
    special = 0x108E08  # first payload word bit 9 marks special display
    assert special & (1 << 9)
    words = _numbered_numeric_words(special)
    assert list(listen_paging._flex_pages(words, {"routing": "02.017.A"})) == []
    rows, _ = listen_paging.read_with_partials(_frame(words), RATE, "flex")
    assert not any(
        row.get("passed") is True or row.get("decoded", row).get("flags") == "K"
        for _, _, row in rows
    )


def test_flex_numbered_numeric_without_special_display_decodes():
    ordinary = 0x108C0A
    assert not ordinary & (1 << 9)
    [item] = list(
        listen_paging._flex_pages(_numbered_numeric_words(ordinary), {"routing": "02.017.A"})
    )
    assert (item["type"], item["text"], item["flags"]) == ("NNM", "32", "K")
    assert "_reason" not in item
    rows, _ = listen_paging.read(_frame(_numbered_numeric_words(ordinary)), RATE, "flex")
    [row] = [row for _, check, row in rows if check and row["type"] == "NNM"]
    assert (row["text"], row["flags"]) == ("32", "K")


def test_flex_numeric_vector_before_payload_area_is_not_checked():
    words: list[int | None] = [0] * 88
    words[0] = paging._flex_sum(2 << 10)
    words[1] = 0x8000 + 5
    words[2] = paging._flex_sum(3 << 4 | 1 << 14)  # kind 3, start=0, count=2
    items = list(listen_paging._flex_pages(words, {"routing": "02.017.A"}))
    assert all(item.get("_reason") == "check_failed" for item in items)
    assert not any(item.get("flags") == "K" for item in items)
    rows, _ = listen_paging.read_with_partials(_frame(words), RATE, "flex")
    assert not any(
        row.get("passed") is True or row.get("decoded", row).get("flags") == "K"
        for _, _, row in rows
    )


def test_flex_long_address_numeric_keeps_embedded_word():
    words: list[int | None] = [0] * 88
    words[0] = paging._flex_sum(3 << 10)
    words[1], words[2] = 10, 0x1FFFFE
    words[3] = paging._flex_sum(3 << 4 | 5 << 7 | 1 << 14)
    words[4], words[5] = 0x12345, 0x54321
    rows, _ = listen_paging.read(_frame(words), RATE, "flex")
    [row] = [row for _, check, row in rows if check and row["type"] == "NUM"]
    assert (row["address"], row["service"], row["text"], row["flags"]) == (
        "0002101258",
        "L",
        "1-848091.2",
        "K",
    )
    assert row["frame_hex"] == "012345054321"


def test_flex_erased_address_short_numeric_audio_is_partial(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    # Damage the third address word past BCH repair while its numeric vector stays intact.
    output = _with_partials(_flex(0x78F3, damage=3, errors=3), "flex")
    passed = [row for _, row in output if row["passed"]]
    assert [(row["decoded"]["address"], row["decoded"]["text"]) for row in passed] == [
        ("0000000037", "PHASE0 TAIL"),
        ("0000000038", "1234"),
    ]
    [partial] = [row for _, row in output if not row["passed"]]
    assert partial["partial_decode"]["reason"] == "check_failed"
    assert partial["check"] is None


def test_flex_native_truncated_phase_keeps_early_page(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    header, body = _alpha_header("HI")
    words = [
        paging._flex_sum(2 << 10),
        0x8000 + 12,
        paging._flex_sum(5 << 4 | 3 << 7 | (1 + len(body)) << 14),
        header,
        *body,
    ]
    wave = _frame_wave(words)
    head = round(0.115 * RATE)
    one_block = round(256 * RATE / 1600)
    iq = np.pad(wave[: head + one_block], RATE // 4)
    rows, _ = listen_paging.read(iq, RATE, "flex")
    assert [(row["type"], row["text"]) for _, check, row in rows if check] == [("ALN", "HI")]
    assert rows[0][2]["frame_hex"]


def test_flex_silent_payload_block_is_truncated_not_checked(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    header, body = _alpha_header("SYNTHETIC PAGE TEXT")
    assert len(body) == 7
    words = [0] * 88
    words[0] = paging._flex_sum(2 << 10)
    words[1] = 0x8000 + 12
    words[2] = paging._flex_sum(5 << 4 | 3 << 7 | (1 + len(body)) << 14)
    words[3] = header
    for index, word in enumerate(body):
        words[4 + index] = word
    complete = _frame(words)
    rows, _ = listen_paging.read(complete, RATE, "flex")
    assert [(row["type"], row["text"], row["flags"]) for _, check, row in rows if check] == [
        ("ALN", "SYNTHETIC PAGE TEXT", "K")
    ]
    # A word-level replay whose second block onwards is silence must not treat
    # all-zero decisions as checked fill.
    bits = np.stack([paging._flex_word(word) for word in (words[:8] + [0] * 80)])
    bits = bits.reshape(11, 8, 32).transpose(0, 2, 1).reshape(-1)
    values, _, available = listen_paging._flex_words(bits)
    assert available == 8
    assert values[8:11] == [None, None, None]
    items = list(listen_paging._flex_pages(values, {"routing": "02.017.A"}, available=available))
    assert [(item["type"], item.get("_reason"), item.get("flags")) for item in items] == [
        ("ALN", "truncated", None)
    ]
    # Through the reader, a carrier that stops after word 7 while the recording
    # continues with an unmodulated carrier (audio silence) is also truncated.
    baud, _, _ = MODES[0x78F3]
    wave = paging._flex_frame(np.random.default_rng(1), 0x78F3, 2, 17)
    head = wave[: round(0.115 * RATE)]
    rows = np.stack([paging._flex_word(word) for word in (words[:8] + [0] * 80)])
    rows = rows.reshape(11, 8, 32).transpose(0, 2, 1).reshape(-1)
    data = (rows.astype(float) * 2 - 1) * 4800
    data[8 * 32 :] = 0.0
    iq = np.pad(fm(np.r_[head, paging._hold(data, baud)], RATE), RATE // 4)
    checked, _ = listen_paging.read(iq, RATE, "flex")
    assert not any(row["type"] == "ALN" for _, check, row in checked if check)
    rows, _ = listen_paging.read_with_partials(iq, RATE, "flex")
    aln = [(check, row) for _, check, row in rows if (row.get("decoded", row)).get("type") == "ALN"]
    assert aln
    for check, row in aln:
        assert check is None and row["passed"] is not True
        assert row["partial_decode"]["reason"] == "truncated"


def _alpha_page_words(start, count, text, *, long=False):
    header, body = _alpha_header(text)
    assert count == 1 + len(body)
    words = [0] * 88
    if long:
        words[0] = paging._flex_sum(3 << 10)
        words[1], words[2] = 10, 0x1FFFFE
        words[3] = paging._flex_sum(5 << 4 | start << 7 | count << 14)
        words[4] = header
        offset = start
    else:
        words[0] = paging._flex_sum(2 << 10)
        words[1] = 0x8000 + 12
        words[2] = paging._flex_sum(5 << 4 | start << 7 | count << 14)
        words[start] = header
        offset = start + 1
    for index, word in enumerate(body):
        if offset + index < len(words):
            words[offset + index] = word
    return words


@pytest.mark.parametrize(
    ("long", "start", "count", "text", "checked"),
    [
        (False, 85, 5, "INVENTED P", False),
        (False, 84, 4, "INVENTED", True),
        (False, 84, 5, "INVENTED P", False),
        (True, 85, 4, "INVENTED", True),
        (True, 85, 5, "INVENTED P", False),
        (True, 86, 4, "INVENTED", False),
    ],
)
def test_flex_native_alpha_page_declared_range(
    long, start, count, text, checked, tmp_path, monkeypatch
):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    words = _alpha_page_words(start, count, text, long=long)
    iq = _frame(words)
    rows, _ = listen_paging.read(iq, RATE, "flex")
    aln = [(check, row) for _, check, row in rows if row["type"] == "ALN"]
    if checked:
        assert len(aln) == 1
        assert aln[0][0] == "BCH and header checksums"
        assert aln[0][1]["text"] == text
        assert aln[0][1]["flags"] == "K"
    else:
        assert aln == []
    partial, _ = listen_paging.read_with_partials(iq, RATE, "flex")
    aln_partial = [
        (check, row) for _, check, row in partial if (row.get("decoded", row)).get("type") == "ALN"
    ]
    if checked:
        assert len(aln_partial) == 1 and "partial_decode" not in aln_partial[0][1]
    else:
        for check, row in aln_partial:
            assert "partial_decode" in row
            assert check is None and row["passed"] is not True

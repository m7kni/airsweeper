"""Only invented near misses through the private packet entry points."""

from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_sensors
from airsweeper.channel import Channel
from airsweeper.harvest.events import packets
from airsweeper.listen import decode_channel
from airsweeper.listen.recordings import Cut
from airsweeper.listen_metadata import normalise
from airsweeper.model import Candidate, Span
from airsweeper.sigmf import Meta
from airsweeper.synth import hdlc, paging
from airsweeper.synth.acars import burst, position
from tests.test_listen_native_paging import _flex
from tests.test_listen_nexus import EURO, train

CENTRE = 100_000
START = datetime(2000, 1, 1, tzinfo=UTC)
MODES = ["pocsag", "flex", "acars", "ax25", "sensor-rtl433"]


def _ax25(*, bad=True, pid=0xF0):
    data = hdlc.ax25("APZTST", "TEST1", 3, pid, b"!0100.00S/00200.00W-090/010")
    fcs = hdlc.fcs(data)
    if bad:
        fcs = bytes([fcs[0] ^ 1, fcs[1]])
    bits = np.unpackbits(np.frombuffer(data + fcs, np.uint8), bitorder="little")
    body = []
    ones = 0
    for bit in bits:
        body.append(bit)
        ones = ones + 1 if bit else 0
        if ones == 5:
            body.append(0)
            ones = 0
    stream = np.concatenate(
        (np.tile(hdlc.FLAG, 24), np.asarray(body, dtype="u1"), np.tile(hdlc.FLAG, 6))
    )
    return np.pad(hdlc.bell202(np.random.default_rng(6), stream), 6000).astype("c8")


def sample(mode, monkeypatch):
    if mode == "sensor-rtl433":
        # Exercise real pulse slicing. No external report supplies the evidence.
        monkeypatch.setattr(
            listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=b"")
        )
        return train(EURO).astype("c8"), 250_000
    if mode == "acars":
        return burst(position(), bad_crc=True), 48_000
    if mode == "ax25":
        return _ax25(), 48_000
    if mode == "flex":
        return _flex(0x78F3, damage=9), 48_000
    return paging.adjacent_pages(text_errors=3), 48_000


def capture(iq, rate):
    spans = (Span(0, len(iq) / rate),)
    candidate = Candidate(0, CENTRE - 9000, CENTRE + 9000, CENTRE, 20, 24, 1, spans)
    channel = Channel(candidate, rate, iq, spans, 0)
    return Meta("sample", "cf32_le", rate, CENTRE, iq.size, START.isoformat(), "sample"), channel


@pytest.mark.parametrize("mode", MODES)
def test_packet_partials_need_retention(mode, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    iq, rate = sample(mode, monkeypatch)
    meta, channel = capture(iq, rate)
    events, counts = packets(meta, channel, "packet-" + mode, True)
    partial = [row for kind, row in events if kind == "messages" and "partial_decode" in row]
    assert len(partial) == 1, "did not retain exactly one partial frame"
    [row] = partial
    summary, other_counts = packets(meta, channel, "packet-" + mode, False)
    assert other_counts == counts and all("partial_decode" not in item for _, item in summary)
    row = normalise(row, mode, "messages")
    repeat = mode == "sensor-rtl433"
    assert row["passed"] is (None if repeat else False) and row.get("check") is None
    assert row["certainty"] == "measured"
    assert row["partial_decode"]["reason"] == ("repeat_only" if repeat else "check_failed")
    blocked = {
        "parties",
        "position_format",
        "latitude",
        "longitude",
        "measurements",
    }
    assert not blocked & row.keys()
    if mode == "flex":
        assert row["decoded"]["text"] == "PH   0 TAIL"
        assert [item["decoded"]["type"] for _, item in events if item["passed"]] == ["NUM", "TON"]
    elif mode == "pocsag":
        assert "address" in row["decoded"]
        assert row["decoded"].get("words")
    elif mode == "ax25":
        assert row["decoded"]["callsigns"] and row["decoded"]["text"]
        assert row["decoded"]["frame_hex"] and row["decoded"]["info_hex"]
    elif mode == "sensor-rtl433":
        assert row["decoded"]["readings"]
        assert not set(row["decoded"]) & {"parties", "position_format", "latitude", "longitude"}
    else:
        assert not blocked & row["decoded"].keys()
    tmp_path.chmod(0o700)
    cut = Cut(tmp_path / "sample", START, rate, CENTRE, rate, "cf32_le", 1, 0, iq.size, ())
    saved = decode_channel(cut, CENTRE, iq, mode, work=tmp_path, channel_rate=rate)
    assert not saved.positions
    assert any(
        v.get("partial_decode", {}).get("reason") == row["partial_decode"]["reason"]
        for v in saved.messages
    )
    if mode != "sensor-rtl433":
        loose = decode_channel(cut, CENTRE, iq, mode, work=tmp_path, database=False)
        assert all("partial_decode" not in item for item in loose.messages)
    if mode == "ax25":
        aprs = decode_channel(cut, CENTRE, iq, "aprs", work=tmp_path, aprs_reports=True)
        assert not aprs.positions
        assert any("partial_decode" in item for item in aprs.messages)
        loose_aprs = decode_channel(
            cut, CENTRE, iq, "aprs", work=tmp_path, aprs_reports=True, database=False
        )
        assert all("partial_decode" not in item for item in loose_aprs.messages)


def test_flex_seam_retains_the_partial_once(tmp_path, monkeypatch):
    from airsweeper.harvest.events import PageJoin

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    iq = _flex(0x78F3, damage=9)
    rate = 48_000
    meta, whole = capture(iq, rate)
    history = PageJoin()
    events = []
    for start, stop in ((0, rate), (rate, iq.size)):
        span = (Span(start / rate, stop / rate),)
        cut = Channel(whole.candidate, rate, iq[start:stop], span, 0)
        output, _ = packets(meta, cut, "packet-flex", True, history=history)
        events.extend(output)
    [partial] = [row for _, row in events if "partial_decode" in row]
    assert partial["sample_offset"] == pytest.approx(0.28 * rate, abs=rate / 1600)
    assert partial["decoded"]["text"] == "PH   0 TAIL"
    assert [row["decoded"]["type"] for _, row in events if row["passed"]] == ["NUM", "TON"]


def test_flex_fallback_tool_is_not_required():
    from airsweeper.decoder_programs import programs_for
    from airsweeper.harvest.readers import programs

    assert not programs("packet-flex"), "cluster requires the optional FLEX decoder"
    assert programs_for("packet-flex", include_optional=True) == ("multimon-ng",)
    assert programs_for("viewer-flex") == ("multimon-ng",)


def test_flex_replay_tracks_the_optional_reader(tmp_path, monkeypatch):
    from airsweeper.harvest.decode import build
    from airsweeper.listen import _reader_revision

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "absent"))
    tool = tmp_path / "multimon-ng"
    try:
        build.cache_clear()
        native = build("packet-flex"), _reader_revision("flex")
        pocsag = build("packet-pocsag"), _reader_revision("pocsag")
        installed = []
        for code in (1, 2):
            tool.write_text(f"#!/bin/sh\nexit {code}\n")
            tool.chmod(0o700)
            build.cache_clear()
            installed.append((build("packet-flex"), _reader_revision("flex")))
            assert (build("packet-pocsag"), _reader_revision("pocsag")) == pocsag
        assert len({native[0], *(item[0] for item in installed)}) == 3
        assert len({native[1], *(item[1] for item in installed)}) == 3
    finally:
        build.cache_clear()


def test_untrustworthy_candidates_do_not_create_a_partial(monkeypatch):
    sensor, sensor_rate = sample("sensor-rtl433", monkeypatch)
    for mode, wave, rate in (
        ("acars", burst(position(), bad_parity=True), 48_000),
        ("ax25", _ax25(pid=0xCC), 48_000),
        ("sensor-rtl433", train(EURO, copies=1), sensor_rate),
        ("sensor-rtl433", np.zeros_like(sensor), sensor_rate),
    ):
        meta, channel = capture(wave, rate)
        events, _ = packets(meta, channel, "packet-" + mode, True)
        assert not events

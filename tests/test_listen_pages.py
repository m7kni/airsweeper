"""Invented paging transmissions, word checks, external process and local writer."""

import json
import sqlite3
import subprocess
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli, listen_paging
from airsweeper.synth import paging
from airsweeper.synth.base import bits_of, fm
from airsweeper.synth.scene import mix, write_scene


def test_numeric_punctuation():
    frame, words = paging._pocsag_message(np.random.default_rng(11), 0)
    # M.584-2: numeric codes 15, 1, 2, 3, 14 sent least significant bit first.
    message = paging._bch(bits_of(0b1_1111_1000_0100_1100_0111, 21))
    batch = [bits_of(paging.POCSAG_IDLE, 32)] * 16
    batch[2 * frame : 2 * frame + 2] = [words[0], message]
    bits = np.concatenate([np.tile([1, 0], 288), bits_of(paging.POCSAG_SYNC, 32), *batch])
    iq = fm(paging._hold(4500 * (1 - 2.0 * bits), 1200), paging.RATE)
    rows, _ = listen_paging.read(iq, paging.RATE, "pocsag")
    assert [row["text"] for _, passed, row in rows if passed] == ["(123)"]


@pytest.mark.parametrize("mode", ["pocsag", "flex"])
def test_paging_export(tmp_path, monkeypatch, mode, capsys):
    def external(command, **kwargs):
        assert command[0] == "multimon-ng" and kwargs["check"]
        assert kwargs["capture_output"] and len(kwargs["input"]) > 22050
        page = b"POCSAG1200: Address:  1 Function: 3 Alpha: example"
        if mode == "flex":
            page = b"FLEX_NEXT|time|1600/4|00.000.A|0001|S|ALN|flags|example"
        return subprocess.CompletedProcess(
            command,
            0,
            b"\n".join([page, page, b"FLEX_NEXT|1600/4|00.000.A|BCH|POS|0:88|1:0|2:0|U:0"]),
        )

    monkeypatch.setattr(listen_paging.subprocess, "run", external)
    rng = np.random.default_rng(1)
    make = paging.make_pocsag if mode == "pocsag" else paging.make_flex
    iq = make(rng, 6)
    iq *= np.exp(2j * np.pi * 120 * np.arange(iq.size) / 48000)
    iq += mix([], 0, 48000, 6, rng, noise_rms=0.06)
    write_scene(tmp_path / "recordings", "sample", iq, 440000000, 48000)
    out = tmp_path / "saved"
    db = out / "listen.db"
    args = [
        "listen",
        "440",
        "--data",
        str(tmp_path),
        "--mode",
        mode,
        "--database",
        str(db),
        "--out",
        str(out),
    ]
    assert cli.main(args) != 0
    assert not db.exists()
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute("select fields from messages where passed=1").fetchall()
    item = json.loads(rows[0][0])
    assert item["decoder"] == "listen_paging" and item["decoder_version"] == 5
    if mode == "flex":
        assert len(rows) == 2
        assert item["decoded"]["text"] == "example"
        assert item["decoded"]["address"] == "0001"
        assert item["sample_offset"] == 0
        assert item["decoded"]["time_basis"] == "range"
        assert 5.9 < item["decoded"]["time_window_s"] <= 6
    else:
        # Only actual codewords, never the invented external line.
        assert item["decoded"]["text"].startswith(paging.TEXT)
        assert item["decoded"]["time_basis"] == "address"
        assert item["sample_offset"] > 0
        assert all("example" not in fields for (fields,) in rows)
    output = str(capsys.readouterr())
    assert "example" not in output and paging.TEXT not in output


def test_pager_noise_and_failure(monkeypatch):
    x = mix([], 0, 48000, 2, np.random.default_rng(9))

    def empty(command, **kwargs):
        return subprocess.CompletedProcess(
            command, 0, b"POCSAG1200: Address:  1 Function: 2 Alpha: example"
        )

    monkeypatch.setattr(listen_paging.subprocess, "run", empty)
    assert listen_paging.read(x, 48000, "pocsag") == ([], (0, 0))

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "multimon-ng", stderr=b"private")

    monkeypatch.setattr(listen_paging.subprocess, "run", fail)
    with pytest.raises(ValueError, match=r"^multimon-ng failed to read the channel$"):
        listen_paging.read(x, 48000, "flex")


@pytest.mark.parametrize("speed", [512, 1200, 2400, 0], ids=["512", "1200", "2400", "flex"])
def test_pages_across_processing_boundaries(speed):
    import shutil

    if not speed and not shutil.which("multimon-ng"):
        pytest.skip("requires multimon-ng with FLEX_NEXT")
    iq = paging.crossing_pages(speed)
    rows, _ = listen_paging.read(iq, paging.RATE, "pocsag" if speed else "flex")
    texts = [row["text"].split("<NUL>")[0] for _, _, row in rows if row["text"]]
    assert texts == [paging.TEXT, paging.TEXT]
    assert [at for at, _, item in rows if item["text"]] == pytest.approx([30, 60], abs=0.4)
    assert all(row["time_basis"] == ("address" if speed else "frame") for _, _, row in rows)


def test_decoder_keeps_one_stream_per_clock(monkeypatch):
    lengths = []

    def external(command, **kwargs):
        stream = kwargs["stdin"]
        lengths.append(len(stream.read()) // 2)
        return subprocess.CompletedProcess(command, 0, b"")

    monkeypatch.setattr(listen_paging.subprocess, "run", external)
    iq = paging.make_flex(np.random.default_rng(7), 63)
    listen_paging.read(iq, paging.RATE, "flex")
    assert 1 <= len(lengths) <= 2
    assert all(abs(n / listen_paging.AUDIO_RATE - 64) < 0.1 for n in lengths)


@pytest.mark.parametrize("speed", [512, 0])
def test_overlapping_timed_page_exports(speed, tmp_path):
    import shutil
    from datetime import UTC, datetime, timedelta

    from airsweeper import listen_store
    from airsweeper.listen import decode_channel
    from airsweeper.listen.recordings import Cut

    if not speed and not shutil.which("multimon-ng"):
        pytest.skip("requires multimon-ng with FLEX_NEXT")
    iq = paging.crossing_pages(speed)
    rate = paging.RATE
    hz = 440000000
    mode = "pocsag" if speed else "flex"
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        for a, b in ((0, 63), (0, 45), (40, 63)):
            cut = Cut(
                tmp_path / "generated",
                start + timedelta(seconds=a),
                rate,
                hz,
                rate,
                "ci8",
                128,
                a * rate,
                b * rate,
                (),
            )
            rows = decode_channel(cut, hz, iq[a * rate : b * rate], mode, work=tmp_path).messages
            assert len(rows) == (2 if b - a == 63 else 1)
            listen_store.write(db, run, tmp_path, [("messages", r) for r in rows], cut.recording())
            stamps = [
                (datetime.fromisoformat(r[0]) - start).total_seconds()
                for r in db.execute("select utc from messages order by utc")
            ]
            assert stamps == pytest.approx([30, 60], abs=0.4)


@pytest.mark.parametrize("speed", [512, 1200, 2400, 0])
def test_page_locations_without_external_reader(speed, monkeypatch):
    # Capture the generated address from the synthesiser independently of the demodulator.
    frame, words = paging._pocsag_message(np.random.default_rng(11), 1)
    address = (int.from_bytes(np.packbits(words[0]).tobytes()) >> 13) * 8 + frame
    line = f"POCSAG{speed}: Address: {address} Function: 3 Alpha: example".encode()
    if not speed:
        line = b"FLEX_NEXT|time|1600/2|01.002.A|0001|S|ALN|flags|example\nFLEX_NEXT|1600/2|01.002.A|BCH|POS|0:88|1:0|2:0|U:0"

    def external(command, **kwargs):
        return subprocess.CompletedProcess(
            command, 0, b"\n".join([line, line.replace(b"01.002.", b"01.018.")])
        )

    monkeypatch.setattr(listen_paging.subprocess, "run", external)
    rows, _ = listen_paging.read(
        paging.crossing_pages(speed), paging.RATE, "pocsag" if speed else "flex"
    )
    assert [at for at, _, _ in rows] == pytest.approx([30, 60], abs=0.4)


@pytest.mark.parametrize("code", [0x78F3, 0x4F97, 0x84E7, 0x215F])
def test_flex_frame_that_stops_after_an_empty_first_block(code, monkeypatch):
    monkeypatch.setattr(
        listen_paging, "run_program", lambda c, **k: subprocess.CompletedProcess(c, 0, b"")
    )
    rng = np.random.default_rng(8)
    iq = paging.empty_flex(rng, code) * np.float32(0.5)
    iq += mix([], 0, paging.RATE, iq.size / paging.RATE, rng, noise_rms=0.03)[: iq.size]
    rows, _ = listen_paging.read(iq, paging.RATE, "flex")
    # The sync word follows 32 reversals and 16 mode bits, 30 ms into each frame.
    assert [at for at, _, _ in rows] == pytest.approx([0.53, 2.405, 4.28], abs=0.001)
    assert all(check and row["type"] == "idle" for _, check, row in rows)
    speed, levels = {
        0x78F3: (1600, 2),
        0x84E7: (3200, 2),
        0x4F97: (3200, 4),
        0x215F: (6400, 4),
    }[code]
    assert {(row["speed"], row["levels"]) for *_, row in rows} == {(speed, levels)}
    assert [row["routing"] for *_, row in rows] == ["03.060", "03.061", "03.062"]
    assert not any("address" in row or "text" in row for *_, row in rows)
    # A block information word with one wrong checksum bit proves nothing.
    monkeypatch.setattr(paging, "_flex_sum", lambda value: value | 1)
    damaged = paging.empty_flex(np.random.default_rng(8), code)
    assert not listen_paging.read(damaged, paging.RATE, "flex")[0]


def test_flex_frame_with_an_address_is_never_idle(monkeypatch):
    monkeypatch.setattr(
        listen_paging, "run_program", lambda c, **k: subprocess.CompletedProcess(c, 0, b"")
    )
    for seed in range(4):
        iq = paging.make_flex(np.random.default_rng(seed), 6)
        assert not listen_paging.read(iq, paging.RATE, "flex")[0]


def test_single_channel_listener_keeps_idle_flex_frames(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from airsweeper.listen import decode_channel
    from airsweeper.listen.recordings import Cut

    monkeypatch.setattr(
        listen_paging, "run_program", lambda c, **k: subprocess.CompletedProcess(c, 0, b"")
    )
    iq = 0.5 * paging.empty_flex(np.random.default_rng(3))
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rate, hz = paging.RATE, 440000000
    cut = Cut(tmp_path / "generated", start, rate, hz, rate, "ci8", 128, 0, len(iq), ())
    rows = decode_channel(cut, hz, iq, "flex", work=tmp_path).messages
    assert [row["decoded"]["type"] for row in rows] == ["idle"] * 3
    # The level comes from the frame alone, not from the silence that follows it.
    assert [row["level_db"] for row in rows] == pytest.approx([-6.02] * 3, abs=0.1)


def test_extra_flex_decoder_in_listen_and_harvest(tmp_path, monkeypatch):
    from airsweeper.harvest import decode, parse

    extras = tmp_path / "extras"
    extras.mkdir()
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extras))
    monkeypatch.setenv("PATH", str(tmp_path))
    tool = extras / "multimon-ng"
    tool.write_text("""#!/bin/sh
/bin/cat > /dev/null
printf '%s\\n' 'FLEX_NEXT|time|1600/4|00.000.A|0001|S|ALN|flags|example' 'FLEX_NEXT|1600/4|00.000.A|BCH|POS|0:88|1:0|2:0|U:0'
""")
    tool.chmod(0o700)
    iq = paging.make_flex(np.random.default_rng(1), 6)
    recordings = tmp_path / "recordings"
    meta = write_scene(recordings, "sample", iq, 440000000, 48000)
    out = tmp_path / "saved"
    db = out / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--data",
                str(tmp_path),
                "--mode",
                "flex",
                "--database",
                str(db),
                "--out",
                str(out),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as conn:
        (fields,) = conn.execute("select fields from messages where passed=1").fetchone()
        assert json.loads(fields)["decoded"]["text"] == "example"
    plan = parse(["440000000:15000:packet-flex"])
    work = decode.Work(recordings / "sample.sigmf-meta", meta, plan, 0, False, tmp_path, True)
    [result] = decode.scan(work, None)[0].values()
    assert any(
        row["passed"] and row["decoded"]["text"] == "example"
        for kind, row in result.output
        if kind == "messages"
    )


def test_harvest_names_idle_flex_frames(tmp_path, monkeypatch):
    from airsweeper.harvest import decode, parse

    monkeypatch.setattr(
        listen_paging, "run_program", lambda c, **k: subprocess.CompletedProcess(c, 0, b"")
    )
    rng = np.random.default_rng(3)
    iq = mix([], 0, paging.RATE, 6.2, rng, noise_rms=0.02)
    wave = paging.empty_flex(rng)
    iq[: wave.size] += 0.4 * wave
    meta = write_scene(tmp_path, "idle", iq, 440000000, paging.RATE)
    plan = parse(["440000000:15000:packet-flex"])
    work = decode.Work(tmp_path / "idle.sigmf-meta", meta, plan, 0, False, tmp_path, True)
    [result] = decode.scan(work, None)[0].values()
    # Without the checked frames, each burst is left as an unknown signal of 0.275 s.
    assert [kind for kind, _ in result.output] == ["messages"] * 3
    for _, row in result.output:
        assert row["passed"] and row["decoded"]["type"] == "idle"
        # From the sync word to the end of the block, and not a search window.
        assert row["length_samples"] == round(0.245 * paging.RATE)
        assert "timing" not in row and not row.get("time_basis")


def test_flex_ambiguous_route_keeps_range():
    pages = [{"routing": "01.002.A"}, {"routing": "01.002.B"}]
    listen_paging._place(pages, {(1, 2): [15.0, 255.0]}, None)
    assert all("at" not in row for row in pages)


@pytest.mark.parametrize("ratio", [0.9895, 1.0, 1.0105])
def test_marginal_clock_keeps_its_exact_fit(ratio):
    # A clock just above 10% of the total, near the ends of the search
    # band. An eighth-rate transform wraps here and the last group is short.
    nominal = 1 / 8
    t = np.arange(4099)
    power = (1 + 0.22 * np.cos(2 * np.pi * nominal * ratio * t)).astype("f4")
    fit = listen_paging.spectral_peak(power, nominal)
    assert fit[0] == pytest.approx(ratio, abs=0.00001)
    assert 0.10 < fit[1] < 0.12
    assert listen_paging.spectral_peak(power, nominal, minimum=0.10) == fit


@pytest.mark.parametrize("length", [12, 42])
def test_clock_changes_only_inside_the_burst(length, monkeypatch):
    # A two second active span ending four seconds into the final block.
    rate = paging.RATE
    base = length - 12
    iq = np.zeros(length * rate, np.complex64)
    iq[(base + 2) * rate : (base + 4) * rate] = 1
    monkeypatch.setattr(listen_paging, "windows", lambda chunk, fs, *args: [(2 * fs, 4 * fs)])
    monkeypatch.setattr(listen_paging, "clock", lambda *args: (1.01, 1.0))
    observed = []

    def read(pcm, mode, stream=None, clock_map=None):
        if clock_map:
            observed.extend(np.interp(np.array([1.0, 3.01, 4.02, 10.02]) + base, *clock_map))

    monkeypatch.setattr(listen_paging, "_read", read)
    list(listen_paging._variants(iq, rate, "pocsag"))
    assert observed == pytest.approx(np.array([1, 3, 4, 10]) + base, abs=0.00015)


@pytest.mark.parametrize("errors", [0, 1, 2, 3])
def test_adjacent_addresses_and_checked_body(errors, monkeypatch):
    # This is deliberately plausible output for an address which *is* in
    # the signal. A count of other valid words cannot prove this text.
    _, words = paging._pocsag_message(np.random.default_rng(11), 1)
    address = (int.from_bytes(np.packbits(words[0]).tobytes()) >> 13) * 8

    def wrong(command, **kwargs):
        line = f"POCSAG1200: Address: {address} Function: 3 Alpha: FALSE"
        return subprocess.CompletedProcess(command, 0, line.encode())

    monkeypatch.setattr(listen_paging.subprocess, "run", wrong)
    iq = paging.adjacent_pages(address_errors=1, text_errors=errors)
    for before, after in [(0, 0), (len(iq) // 3, 0), (0, 7 * paging.RATE), (0, 9 * paging.RATE)]:
        rows, _ = listen_paging.read(np.pad(iq, (before, after)), paging.RATE, "pocsag")
        assert [v["text"] for _, check, v in rows if check and v["address"] == address] == ["", ""]
        assert len(rows) == 3
        _, check, fields = rows[2]
        assert fields["address_corrected"]
        if errors == 3:
            assert not check and fields["certainty"] == "uncertain" and fields["text"] is None
        else:
            assert check and fields["text"].startswith(paging.TEXT)
            assert fields["corrected_words"] == 1 + bool(errors)
            assert fields["corrected_bits"] == errors + 1


@pytest.mark.parametrize("has_good_phase", [False, True])
def test_flex_only_its_own_checked_phase(monkeypatch, has_good_phase):
    def external(command, **kwargs):
        assert set(kwargs["env"]) == {"PATH"}
        lines = [
            b"FLEX_NEXT|time|1600/4|00.000.A|0001|S|ALN|flags|damaged",
            b"FLEX_NEXT|1600/4|00.000.A|BCH|POS|0:87|1:0|2:0|U:1",
            b"FLEX_NEXT|time|1600/4|00.000.B|0002|S|ALN|flags|good",
            b"FLEX_NEXT|1600/4|00.000.B|BCH|POS|0:86|1:1|2:1|U:0",
            b"FLEX_NEXT|time|1600/4|00.001.B|0003|S|ALN|flags|unproved",
        ]
        if not has_good_phase:
            del lines[2:4]
        return subprocess.CompletedProcess(command, 0, b"\n".join(lines))

    monkeypatch.setattr(listen_paging.subprocess, "run", external)
    rows, counts = listen_paging.read(
        paging.make_flex(np.random.default_rng(1), 4), paging.RATE, "flex"
    )
    if not has_good_phase:
        assert not rows and counts == (87, 1)
        return
    assert counts == (175, 1)
    [(_, check, data)] = rows
    assert check and data["text"] == "good"
    assert data["phase_corrected_words"] == 2 and data["phase_corrected_bits"] == 3


def test_unchecked_page_not_recorded_as_a_checked_message(tmp_path):
    iq = np.pad(paging.adjacent_pages(text_errors=3), 10000)
    write_scene(tmp_path / "recordings", "damaged", iq, 440000000, paging.RATE)
    db = tmp_path / "saved" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--data",
                str(tmp_path),
                "--mode",
                "pocsag",
                "--database",
                str(db),
                "--out",
                str(db.parent),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "select passed,text,fields from messages order by sample_offset"
        ).fetchall()
    assert [r[0] for r in rows] == [1, 1, 0]
    assert not rows[2][1] and json.loads(rows[2][2])["decoded"]["certainty"] == "uncertain"


@pytest.mark.parametrize("speed", [512, 1200, 2400, 0])
def test_page_window_union(speed):
    import shutil

    if not speed and not shutil.which("multimon-ng"):
        pytest.skip("requires multimon-ng with FLEX_NEXT")
    rate = paging.RATE
    iq = paging.crossing_pages(speed)[27 * rate : 33 * rate]
    mode = "pocsag" if speed else "flex"

    def identities(y):
        from airsweeper.listen_store import page_identity

        return [page_identity(d) for _, check, d in listen_paging.read(y, rate, mode)[0] if check]

    reference = identities(iq)
    assert len(reference) == 1
    assert (
        identities(np.pad(iq, (2 * rate, 0))) == identities(np.pad(iq, (0, 2 * rate))) == reference
    )
    rng = np.random.default_rng(9)
    noise = 0.01 * (rng.normal(size=len(iq)) + 1j * rng.normal(size=len(iq)))
    assert not identities(noise)
    assert not identities(noise + iq * np.exp(2j * np.pi * 0.41 * np.arange(len(iq))))


@pytest.mark.parametrize("speed", [512, 1200, 2400, 0])
@pytest.mark.parametrize("lookahead", [False, True])
def test_harvest_joins_only_contiguous_cuts(speed, lookahead):
    import shutil

    from airsweeper.channel import Channel
    from airsweeper.harvest import amateur, decode, events
    from airsweeper.harvest.stream import Tuning
    from airsweeper.model import Candidate, Span
    from airsweeper.sigmf import Meta

    if not speed and not shutil.which("multimon-ng"):
        pytest.skip("requires multimon-ng with FLEX_NEXT")
    rate = paging.RATE
    iq = paging.crossing_pages(speed)[27 * rate : 33 * rate]
    decoder = "packet-pocsag" if speed else "packet-flex"
    meta = Meta("scene", "cf32_le", rate, 440000000, 8 * rate, "2000-01-01T00:00:00Z", "scene")

    def run(gap):
        ctx = decode.reader_context(decoder)
        assert ctx.before == ctx.ahead == 4 and ctx.owns_overlap
        assert ctx.packet_history is events.PageJoin
        history = ctx.packet_history()
        tune = Tuning(440000000, 18000)
        frames = []
        times = []
        for start, x in [
            (0, iq[: 3 * rate]),
            (3 + gap, iq[3 * rate :]),
            (6 + gap, np.zeros(rate, "c8")),
        ]:
            spans = (Span(start, start + len(x) / rate),)
            candidate = Candidate(0, 439991000, 440009000, 440000000, 20, 24, 1, spans)
            cut = Channel(candidate, rate, x, spans, 1e-6)
            frames.append((start, tune, cut, start * rate + len(x)))
        for (_, _, cut, _), extra in amateur.extended(frames, {tune: ctx.ahead}):
            rows, _ = events.packets(
                meta, cut, decoder, True, history=history, extra=extra if lookahead else None
            )
            if lookahead:
                assert all(
                    cut.times[0].start <= row["sample_offset"] / rate < cut.times[0].stop
                    for _, row in rows
                    if row["passed"]
                )
            times.extend(row["sample_offset"] / rate for _, row in rows if row["passed"])
        return times

    assert run(0) == pytest.approx([3], abs=0.4)
    assert not run(1)


def test_pocsag_seam_preserves_addresses_in_the_owned_interval():
    rate = paging.RATE
    iq = mix([], 0, rate, 8, np.random.default_rng(42))
    burst = paging.adjacent_pages()
    for first in (rate, 4 * rate - rate // 2, 6 * rate):
        iq[first : first + len(burst)] += burst

    # Include a burst crossing the ownership boundary and one wholly on either side.
    def addresses(rows):
        return [(t, d["address"]) for t, check, d in rows if check and 4 <= t < 8]

    full, _ = listen_paging.read(iq, rate, "pocsag")
    seam, _ = listen_paging.read(iq, rate, "pocsag", owned=(4 * rate, 8 * rate))
    assert any(t < 5 for t, _ in addresses(full)) and any(t > 6 for t, _ in addresses(full))
    assert addresses(seam) == addresses(full)


def test_competing_clocks_cannot_vote_by_page_count():
    earlier = {"address": 1, "function": 3, "at": 0.1, "text": "example", "corrected_bits": 0}
    other = dict(earlier, at=0.104, text="competing")
    repeat = dict(earlier, at=0.114)
    later = dict(earlier, at=0.2)
    merged = list(listen_paging._combine([[earlier, repeat], [other, later]], "pocsag"))
    assert len(merged) == 4
    assert [v["text"] for v in merged[:2]] == ["example", "competing"]
    assert all(v["certainty"] == "disputed" for v in merged[:2])
    assert merged[2:] == [repeat, later]
    addresses = list(listen_paging._combine([[earlier], [dict(other, address=2)]], "pocsag"))
    assert [v["address"] for v in addresses] == [1, 2]
    assert all(v["certainty"] == "disputed" for v in addresses)


@pytest.mark.parametrize("mode", ["pocsag", "flex"])
@pytest.mark.parametrize("seconds", [20, 60, 180])
def test_continuous_pages(mode, seconds):
    import shutil

    from airsweeper.channel import Channel
    from airsweeper.harvest.events import PageJoin
    from airsweeper.listen_bursts import spans
    from airsweeper.model import Candidate, Span

    rate = paging.RATE
    iq, expected = paging.continuous_pages(mode, seconds)
    cuts = list(spans(iq, rate, paging=True))
    assert len(cuts) == 1
    start, end = cuts[0]
    assert start <= rate and end >= (seconds + 1) * rate
    if mode == "flex" and not shutil.which("multimon-ng"):
        pytest.skip("full FLEX read requires multimon-ng with FLEX_NEXT")

    def times(rows):
        return [at for at, check, row in rows if check and row["text"].startswith(paging.TEXT)]

    assert times(listen_paging.read(iq, rate, mode)[0]) == pytest.approx(expected, abs=0.005)

    # The same pages must survive the harvest's window boundaries exactly once.
    history = PageJoin()
    recovered = []
    for first in range(0, seconds + 2, 10):
        part = iq[first * rate : (first + 10) * rate]
        intervals = (Span(first, first + len(part) / rate),)
        candidate = Candidate(0, -9000, 9000, 0, 20, 24, 1, intervals)
        cut = Channel(candidate, rate, part, intervals, 1e-6)
        rows, _ = listen_paging.read(part, rate, mode)
        recovered.extend(first + at for at in times(history.join(cut, mode, rows)))
    assert recovered == pytest.approx(expected, abs=0.005)


@pytest.mark.parametrize("paging_gate,seconds", [(False, 4), (True, 22)])
def test_only_real_gap_splits_two_carriers(paging_gate, seconds):
    from airsweeper.listen_bursts import spans

    rate = 48000
    iq = np.ones((seconds * 2 + 1) * rate, np.complex64)
    iq[seconds * rate : (seconds + 1) * rate] *= 0.02
    first, last = spans(iq, rate, paging=paging_gate)
    assert first[0] == 0 and last[1] == len(iq)
    assert seconds <= first[1] / rate < seconds + 0.05
    assert seconds + 0.95 < last[0] / rate <= seconds + 1


def test_flex_restart_keeps_whole_and_burst_phases(monkeypatch):
    rate = paging.RATE
    iq = np.full(10 * rate, 0.02, np.complex64)
    iq[rate : 3 * rate] = 1

    def external(command, **kwargs):
        # A restart loses phase B. Only the local gain recovers C.
        full = len(kwargs["input"]) > 8 * listen_paging.AUDIO_RATE * 2
        phases = "AB" if full else "AC"
        lines = []
        for phase in phases:
            lines.append(f"FLEX_NEXT|time|3200/4|01.001.{phase}|0001|S|ALN|flags|example")
            lines.append(f"FLEX_NEXT|3200/4|01.001.{phase}|BCH|POS|0:88|1:0|2:0|U:0")
        return subprocess.CompletedProcess(command, 0, "\n".join(lines).encode())

    monkeypatch.setattr(listen_paging.subprocess, "run", external)
    rows, _ = listen_paging.read(iq, rate, "flex")
    assert sorted(item["routing"] for _, check, item in rows if check) == [
        "01.001.A",
        "01.001.B",
        "01.001.C",
    ]


def _page_rows(*blocks):
    bits = np.concatenate([np.tile([1, 0], 288), *blocks, np.tile([1, 0], 32)])
    iq = fm(paging._hold(4500 * (1 - 2.0 * bits), 1200), paging.RATE)
    rows, _ = listen_paging.read(iq, paging.RATE, "pocsag")
    return [(bool(check), row["text"], row.get("certainty")) for _, check, row in rows]


def test_filler_ends_a_page_but_a_high_address_pair_still_rings():
    high = paging._bch(bits_of((1 << 20) - 1, 21))
    filler = paging._bch(bits_of((1 << 20) - 9, 21))
    _, words = paging._pocsag_message(np.random.default_rng(3), 0)
    rows = _page_rows(bits_of(paging.POCSAG_SYNC, 32), high, high, *words, *[filler] * 11)
    assert rows == [(True, "", None)] * 2 + [(True, paging.DIGITS.ljust(10), None)]


@pytest.mark.parametrize("end", ["gap", "failed", "eof", "address", "idle"])
def test_unproven_end_keeps_only_the_recipient(end):
    sync = bits_of(paging.POCSAG_SYNC, 32)
    idle = bits_of(paging.POCSAG_IDLE, 32)
    _, words = paging._pocsag_message(np.random.default_rng(3), 0)
    first = [sync, *[idle] * (16 - len(words)), *words]
    damaged = (idle if end == "idle" else words[0]).copy()
    damaged[:2] ^= 1
    tail = {
        "gap": [idle, sync, *[idle] * 16],
        "failed": [sync, *[np.zeros(32)] * 16],
        "eof": [],
        "address": [sync, damaged, *[idle] * 15],
        "idle": [sync, damaged, *[idle] * 15],
    }
    assert _page_rows(*first, *tail[end]) == [(False, None, "uncertain")]


@pytest.mark.parametrize("errors", [1, 2])
def test_damaged_sync_needs_an_exact_neighbour(errors):
    sync = bits_of(paging.POCSAG_SYNC, 32)
    damaged = bits_of(paging.POCSAG_SYNC ^ ((1 << errors) - 1), 32)
    idle = bits_of(paging.POCSAG_IDLE, 32)
    _, words = paging._pocsag_message(np.random.default_rng(3), 0)
    page = [damaged, *words, *[idle] * 13]
    empty = [sync, *[idle] * 16]
    assert _page_rows(*page) == []
    expected = [(True, paging.DIGITS.ljust(10), None)]
    assert _page_rows(*empty, *page) == expected
    assert _page_rows(*page, *empty) == expected

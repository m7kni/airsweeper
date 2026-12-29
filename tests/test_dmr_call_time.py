"""Silent decoder files and invented downlink syncs on a known recording clock."""

import json
import os
import wave

import numpy as np
import pytest

from airsweeper import listen_dmr
from airsweeper.listen import decoder
from airsweeper.listen.sync import Transmission
from airsweeper.synth import fourfsk as f


def _input(
    monkeypatch,
    first,
    second,
    files,
    *,
    offset=0,
    mode="dmr",
    header=False,
    code=None,
    terminator=None,
):
    rng = np.random.default_rng(21)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)

    def slot(syncs):
        bursts = [idle] * max(80, max([*first, *second]) + 8)
        for cycle in syncs:
            # Only A carries sync. No embedded link or checked header to locate the file.
            bursts[cycle] = f.dmr_superframe(rng, f.BS_VOICE)[0]
            for step in range(1, 6):
                bursts[cycle + step] = f.random_bits(rng, 264)
        if header and syncs:
            bursts[syncs[0] - 1] = f.dmr_header(f.LC_HEADER, f.BS_DATA)
        if terminator is not None and syncs:
            bursts[terminator] = f.dmr_header(f.TERMINATOR, f.BS_DATA)
        return bursts

    iq = np.pad(f.dmr_iq(f.dmr_downlink(rng, slot(first), slot(second))), (offset, 0))
    tx = Transmission(offset, len(iq), offset, mode)

    def silent_files(command, folder, seconds):
        (folder / "calls").mkdir()
        events = []
        log = []
        for n, (number, source, duration) in enumerate(files):
            target = f.TALKGROUP if source == f.SOURCE else 1
            log.append(f"SLOT {number} TGT={target} SRC={source}\n")
            if code is not None:
                events.append(f"TGT: {target}; SRC: {source}; CC: {code:02d}; Slot {number};\n")
            path = folder / f"calls/{n}_TGT_{target}_SRC_{source}.wav"
            with wave.open(str(path), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", ""))
                wav.writeframes(bytes(round(16000 * duration)))
            os.utime(path, (n, n))
        (folder / "diagnostics").write_text("".join(log))
        (folder / "events").write_text("".join(events))

    monkeypatch.setattr(decoder, "run", silent_files)
    return iq, tx


def _read(tmp_path, monkeypatch, first, second, files, **kwargs):
    iq, tx = _input(monkeypatch, first, second, files, **kwargs)
    rows = None if tx.first else listen_dmr.read(iq, 48000)[0]
    calls, _ = decoder.decode(decoder.Dsd(), tmp_path, tx, iq, rows)
    assert [(c.slot, c.source, c.seconds) for c in calls] == [
        (s, str(source), duration) for s, source, duration in files
    ]
    assert len({c.wav for c in calls}) == len(files)
    return calls, tx


@pytest.mark.parametrize("offset", [0, 48000])
def test_paused_slot_clock(tmp_path, monkeypatch, offset):
    files = [(1, 2, 0.36), (2, 3, 0.72), (1, 2, 0.36)]
    calls, tx = _read(tmp_path, monkeypatch, [6, 54], [9, 15], files, offset=offset)
    # Each 60 ms cycle starts with 2.5 ms of common signalling before slot one's burst.
    assert [c.sample - offset for c in calls] == pytest.approx([17400, 27480, 155640], abs=10)
    assert [c.basis for c in calls] == ["frame"] * 3
    marks = [(offset / 48000 + 3.26, {"type": "privacy header", "slot": 1, "protected": True})]
    parts = listen_dmr.voice_calls(calls, [], tx, marks)
    assert [bool(c.encrypted) for c, _ in parts] == [False, False, True]


def test_dmr_incompatible_length_keeps_estimate(tmp_path, monkeypatch):
    # An extra 240 ms is not normal padding. It cannot justify timing
    # from two superframes.
    calls, _ = _read(tmp_path, monkeypatch, [6, 12], [], [(1, 2, 0.96)])
    assert calls[0].basis == "onset" and not calls[0].voice_runs
    assert calls[0].seconds == 0.96


def test_dmr_truncated_tail(tmp_path, monkeypatch):
    calls, _ = _read(tmp_path, monkeypatch, [6, 12], [], [(1, 2, 0.54)])
    assert calls[0].sample == pytest.approx(17400, abs=10)
    assert calls[0].seconds == 0.54 and calls[0].basis == "frame"


def test_dmr_missed_sync_is_not_a_call_boundary(tmp_path, monkeypatch):
    calls, _ = _read(tmp_path, monkeypatch, [6, 18], [], [(1, 2, 0.36), (1, 2, 0.36)])
    assert [(c.sample, c.basis) for c in calls] == [(0, "onset"), (17280, "elapsed")]
    assert not any(c.voice_runs for c in calls)


@pytest.mark.parametrize("layout", ["mobile", "mixed", "two slots", "unknown"])
def test_dmr_mobile_clock(tmp_path, monkeypatch, layout):
    second = {"two slots": 2, "unknown": 0}.get(layout, 1)
    files = [(1, 2, 1.8), (second, 3, 0.72)]
    extra = [6, 12, 18, 24, 30, 48, 54] if layout == "mixed" else []
    # A separate downlink can itself fit both files. Mixed evidence is
    # not a licence to choose either of the two clocks.
    iq, _ = _input(monkeypatch, extra or [6], [], files)
    rng = np.random.default_rng(7)
    mobile = np.zeros(6 * 48000, dtype=np.complex64)
    for start, count in [(26880, 5), (215040, 2)]:
        for n in range(count):
            burst = f.dmr_superframe(rng, f.MS_VOICE)[0]
            at = start + n * 17280
            mobile[at : at + 1320] = f.dmr_iq(burst)
    if extra:
        mobile = np.concatenate([mobile, iq])
    tx = Transmission(0, len(mobile), 0, "dmr")
    calls, _ = decoder.decode(decoder.Dsd(), tmp_path, tx, mobile)
    assert [c.seconds for c in calls] == [1.8, 0.72]
    if layout == "mobile":
        assert [c.sample for c in calls] == pytest.approx([26880, 215040], abs=10)
        assert [c.basis for c in calls] == ["frame", "frame"]
    else:
        assert [c.sample for c in calls] == [0, 86400 if extra else 0]
        assert not any(c.voice_runs for c in calls)


def test_joined_runs_keep_one_file_and_all_seconds(tmp_path, monkeypatch):
    files = [(1, 2, 0.72), (1, 2, 0.36)]
    calls, _ = _read(tmp_path, monkeypatch, [6, 30, 54], [], files)
    assert [c.sample for c in calls] == pytest.approx([17400, 155640], abs=10)


def test_ambiguous_runs_keep_elapsed(tmp_path, monkeypatch):
    files = [(1, 2, 0.36), (1, 2, 0.36)]
    calls, _ = _read(tmp_path, monkeypatch, [6, 30, 54], [], files)
    assert [(c.sample, c.basis) for c in calls] == [(0, "onset"), (17280, "elapsed")]
    assert not any(c.voice_runs for c in calls)


def test_known_other_pair_excludes_first_run(tmp_path, monkeypatch):
    calls, _ = _read(tmp_path, monkeypatch, [6, 54], [], [(1, 2, 0.36)], header=True)
    assert calls[0].sample == pytest.approx(155640, abs=10)


def _harvest(tmp_path, monkeypatch, iq, tx, *, start=0):
    from airsweeper import listen
    from airsweeper.channel import Channel
    from airsweeper.harvest import events
    from airsweeper.model import Candidate, Span
    from airsweeper.sigmf import Meta

    hz = 440_000_000
    monkeypatch.setattr(listen, "transmissions", lambda *_: [tx])
    meta = Meta(
        "demo", "cf32_le", 48000, hz, start * 48000 + len(iq), "2026-01-01T00:00:00Z", "demo"
    )
    spans = (Span(start, start + len(iq) / 48000),)
    candidate = Candidate(hz, hz - 5000, hz + 5000, hz, 10, 0, 1, spans)
    channel = Channel(candidate, 48000, iq, spans, 0)
    batch = events.voice(meta, channel, "dmr", tmp_path, tmp_path / meta.file, pcm=True)
    return [row for kind, row in batch if kind == "calls"]


@pytest.mark.parametrize(
    "case", ["late", "restricted", "zero", "conflict", "zero conflict", "missing", "other"]
)
def test_late_entry_colour(tmp_path, monkeypatch, case):
    # Late entry: no data header. Ten voice syncs, nine checked embedded links.
    code = 3 if case == "other" else 0
    _input(monkeypatch, [6], [], [(1, f.SOURCE, 3.42)], code=code)
    rng = np.random.default_rng(15)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)
    bursts = [idle]
    for _ in range(10):
        bursts.extend(f.dmr_superframe(rng, f.BS_VOICE))
    bursts[2:7] = [f.random_bits(rng, 264) for _ in range(5)]
    iq = f.dmr_iq(f.dmr_downlink(rng, bursts, [idle] * len(bursts)))[2479:]
    tx = Transmission(0, len(iq), 0, "dmr")
    read = listen_dmr.read

    def observed(*args, **kwargs):
        rows, counts = read(*args, **kwargs)
        links = [link for _, check, link in rows if check and link["type"] == "voice link header"]
        assert len(links) == 9
        if case == "restricted":
            links[-1]["protected"] = True
        if case in ("conflict", "zero conflict"):
            links[-1]["colour"] = 6 if case == "conflict" else 0
        for link in links:
            if case == "zero":
                link["colour"] = 0
            if case == "missing":
                link["source"] = None
        return rows, counts

    monkeypatch.setattr(listen_dmr, "read", observed)
    [call] = _harvest(tmp_path, monkeypatch, iq, tx)
    assert call["seconds"] == 3.42
    if case in ("late", "restricted"):
        assert call["sample_offset"] == pytest.approx(521, abs=10)
        assert call["code"] == "CC 05" and call["colour"] == 5
        assert call["encrypted"] is (case == "restricted")
        assert bool(call["file"]) == (case == "late")
    elif case == "zero":
        assert call["code"] == "CC 00" and call["colour"] == 0
        assert call["encrypted"] is False and call["file"]
    else:
        assert call["sample_offset"] == 0 and call["time_basis"] == "onset"
        assert call["code"] == f"CC {code:02d}" and call["colour"] == code
        assert call["encrypted"] is None and call["file"]


def test_late_entry_colour_header_and_direct_association(tmp_path, monkeypatch):
    from dataclasses import replace

    iq, tx = _input(monkeypatch, [6], [], [(1, f.SOURCE, 0.36)], code=0, header=True)
    rows, _ = listen_dmr.read(iq, 48000)
    [placed], _ = decoder.decode(decoder.Dsd(), tmp_path, tx, iq, rows)
    assert placed.basis == "link" and placed.code == "CC 05"
    [original], _ = decoder.Dsd().read(tmp_path, tx)
    assert original.code == "CC 00"
    [(matched, fields)] = listen_dmr.voice_calls([original], rows, tx)
    assert matched.code == "CC 05" and fields["colour"] == 5
    mark = (0.32, {"type": "privacy header", "slot": 1, "colour": 0, "protected": True})
    [(withheld, _)] = listen_dmr.voice_calls([original], rows, tx, [mark])
    assert withheld.encrypted and not withheld.wav
    for missing in (replace(original, slot=None), replace(original, talkgroup="0")):
        [(unchanged, _)] = listen_dmr.voice_calls([missing], rows, tx)
        assert unchanged == missing


def test_voice_runs_use_recording_clock(tmp_path, monkeypatch):
    iq, tx = _input(monkeypatch, [6, 54], [], [(1, 2, 0.72)])
    [call] = _harvest(tmp_path, monkeypatch, iq, tx, start=7)
    assert call["sample_offset"] == pytest.approx(7 * 48000 + 17400, abs=10)
    assert np.array(call["voice_runs"]) == pytest.approx(
        np.array([[7.3625, 7.7225], [10.2425, 10.6025]]), abs=0.001
    )


def test_harvest_retains_both_files_at_recording_times(tmp_path, monkeypatch):
    files = [(1, 2, 0.36), (1, 2, 0.36)]
    iq, tx = _input(monkeypatch, [6, 54], [], files)
    calls = _harvest(tmp_path, monkeypatch, iq, tx)
    assert [c["sample_offset"] for c in calls] == pytest.approx([17400, 155640], abs=10)
    assert len({c["file"] for c in calls}) == 2
    for call in calls:
        assert call["time_basis"] == "frame" and call["time_window_s"] is None
        with wave.open(str(tmp_path / "audio" / call["file"]), "rb") as wav:
            assert wav.getnframes() == 2880


def _stored_call(tmp_path, call, stop):
    from airsweeper import listen_store

    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        listen_store.replace(
            db,
            run,
            tmp_path / "audio",
            [("calls", call)],
            {"path": str(tmp_path / "demo")},
            frequency_hz=440_000_000,
            decoder="listen-dmr",
            generation=1,
            stop=stop,
        )
        return json.loads(db.execute("SELECT fields FROM calls").fetchone()[0])


@pytest.mark.parametrize("header", [False, True])
@pytest.mark.parametrize("joined", [False, True])
def test_short_final_run_clock(tmp_path, monkeypatch, header, joined):
    from airsweeper.harvest import copies

    cycles = [6, 30] if joined else [6]
    duration = 0.48 if joined else 0.06
    files = [(1, f.SOURCE, duration)]
    iq, tx = _input(
        monkeypatch, cycles, [], files, header=header, terminator=32 if joined else None
    )
    late = 2.12 if joined else 0.65
    read = listen_dmr.read

    def timed_mark(*args, **kwargs):
        if kwargs.get("privacy") is not None:
            mark = {"type": "privacy header", "slot": 1, "protected": True}
            kwargs["privacy"].append((late, mark))
        return read(*args, **kwargs)

    monkeypatch.setattr(listen_dmr, "read", timed_mark)
    call, burst = _harvest(tmp_path, monkeypatch, iq, tx)
    assert burst["burst"] and burst["encrypted"] and burst["sample_offset"] == round(late * 48000)
    assert call["time_basis"] == ("link" if header else "frame")
    assert not call["encrypted"] and call["seconds"] == duration
    with wave.open(str(tmp_path / "audio" / call["file"]), "rb") as wav:
        assert wav.getnframes() == round(duration * 8000)
    saved = _stored_call(tmp_path, call, len(iq))
    expected = [[0.3625, 0.7225], [1.8025, 1.9225]] if joined else [[0.3625, 0.4225]]
    assert np.array(saved["voice_runs"]) == pytest.approx(np.array(expected), abs=0.001)
    reading = copies.reading(saved, 48000)
    for at, match in [(late, set()), (expected[-1][1] - 0.01, {0})]:
        other = dict(
            burst,
            source=call["source"],
            destination=call["destination"],
            sample_offset=round(at * 48000),
            frequency_hz=440_001_000,
        )
        assert copies.twins([reading, copies.reading(other, 48000)]) == match


def test_short_final_run_margin(tmp_path, monkeypatch):
    [call], tx = _read(tmp_path, monkeypatch, [6, 12, 18, 24, 30, 36], [], [(1, 2, 1.86)])
    [(first, stop)] = call.voice_runs
    assert stop - first == 89280 and call.seconds == 1.86
    mark = {"type": "privacy header", "slot": 1, "protected": True}
    for at in (first + 1, stop - 1, stop + 5760):
        [(withheld, _)] = listen_dmr.voice_calls([call], [], tx, [(at / 48000, mark)])
        assert withheld.encrypted and not withheld.wav
    (kept, _), (separate, _) = listen_dmr.voice_calls(
        [call], [], tx, [((stop + 5761) / 48000, mark)]
    )
    assert kept.wav == call.wav and separate.burst


@pytest.mark.parametrize("terminator", [None, 13])
def test_short_final_run_is_not_assumed(tmp_path, monkeypatch, terminator):
    # One complete superframe plus a single burst, then four full
    # superframes. The last run must not lose 300 ms from the first.
    [call], tx = _read(
        tmp_path,
        monkeypatch,
        [6, 12, 30, 36, 42, 48],
        [],
        [(1, f.SOURCE, 1.86)],
        terminator=terminator,
    )
    (first, end), (last, stop) = call.voice_runs
    assert end - first == (20160 if terminator else 34560)
    assert stop - last == 69120 and call.seconds == 1.86
    mark = {"type": "privacy header", "slot": 1, "protected": True}
    for at in (first + 19000, last + 67000):
        [(withheld, _)] = listen_dmr.voice_calls([call], [], tx, [(at / 48000, mark)])
        assert withheld.encrypted and not withheld.wav


@pytest.mark.parametrize("layout", ["joined", "link", "pause", "neighbours"])
def test_disjoint_voice_times(tmp_path, monkeypatch, layout):
    from airsweeper.harvest import copies

    separate = layout == "neighbours"
    header = layout in ("link", "neighbours")
    source = f.SOURCE if header else 2
    files = [(1, source, 1.8)] * 2 if separate else [(1, source, 3.6)]
    cycles = [*range(16, 46, 6), *range(333, 363, 6)]
    iq, tx = _input(monkeypatch, cycles, [], files, header=header)
    read = listen_dmr.read

    def timed_mark(*args, **kwargs):
        if kwargs.get("privacy") is not None:
            mark = {"type": "privacy header", "slot": 1, "protected": True}
            kwargs["privacy"].append((3.5 if layout == "pause" else 20.5, mark))
        return read(*args, **kwargs)

    monkeypatch.setattr(listen_dmr, "read", timed_mark)
    calls = _harvest(tmp_path, monkeypatch, iq, tx)
    if separate:
        clear, restricted = calls
        assert clear["file"] and clear["encrypted"] is False
        assert not restricted["file"] and restricted["encrypted"]
        assert clear["seconds"] == restricted["seconds"] == 1.8
        [early], [late] = clear["voice_runs"], restricted["voice_runs"]
        assert early[1] < 3 and late[0] > 19
        return
    if layout == "pause":
        call, burst = calls
        assert call["file"] and not call["encrypted"] and burst["burst"]
        assert burst["sample_offset"] == 168000
        return
    [call] = calls
    assert call["encrypted"] and not call["file"] and call["seconds"] == 3.6
    assert call["time_basis"] == ("link" if header else "frame")
    saved = _stored_call(tmp_path, call, len(iq))
    assert np.asarray(saved["voice_runs"]) == pytest.approx(
        np.array([[0.9625, 2.7625], [19.9825, 21.7825]]), abs=0.001
    )
    for at, expected in [(20.5, {0}), (3.5, set()), (19.9, {0})]:
        for burst in (True, False):
            other = dict(
                call,
                sample_offset=round(at * 48000),
                burst=burst,
                seconds=0.0275 if burst else 0.4,
                frequency_hz=440_001_000,
            )
            other.pop("voice_runs", None)
            readings = [
                copies.reading(dict(saved, encrypted=False), 48000),
                copies.reading(other, 48000),
            ]
            assert copies.twins(readings) == expected


@pytest.mark.parametrize(
    "case,withhold",
    [
        ("all", True),
        ("other pair", True),
        ("empty", False),
        ("unmarked", False),
        ("clear", False),
        ("different slot", False),
        ("partial", False),
        ("unchecked", False),
        ("mixed identity", False),
        ("unknown file", False),
        ("both fit", False),
        ("eligible only", True),
    ],
)
def test_all_possible_runs(tmp_path, monkeypatch, case, withhold):
    # Without a length fit both runs remain possible. If two fit, the
    # longer third run must not decide the fate of either.
    source = 0 if case == "unknown file" else 2
    cycles = [18, 24, 48, 54, 78, 84, 90]
    if case not in ("both fit", "eligible only"):
        cycles = [18, 24, 42, 48, 54]
    duration = 0.72 if case in ("both fit", "eligible only") else 0.12
    iq, tx = _input(monkeypatch, cycles, [], [(1, source, duration)])
    read = listen_dmr.read

    def observations(*args, **kwargs):
        rows, counts = read(*args, **kwargs)
        mark = {
            "type": "voice link header",
            "kind": "voice",
            "slot": 1,
            "colour": 5,
            "source": 2,
            "destination": 1,
            "group": True,
            "protected": True,
            "parties": [],
        }
        if case == "empty":
            mark["source"] = 3
        rows.append((1.09375, "checked", mark))
        later: dict = mark.copy()
        if case == "different slot":
            later["slot"] = 2
        elif case == "partial":
            later["destination"] = None
        elif case in ("other pair", "mixed identity"):
            later["source"] = 3
        if case not in ("unmarked", "both fit"):
            at = 2.89375 if case == "eligible only" else 2.53375
            rows.append((at, "" if case == "unchecked" else "checked", later))
        if case == "clear":
            rows.append(
                (3.49375, "checked", dict(mark, type="voice link terminator", protected=False))
            )
        if case == "mixed identity":
            rows.append((2.89375, "checked", mark))
        return rows, counts

    monkeypatch.setattr(listen_dmr, "read", observations)
    call, *bursts = _harvest(tmp_path, monkeypatch, iq, tx)
    assert call["sample_offset"] == 0 and call["time_basis"] == "onset"
    assert "voice_runs" not in call and call["seconds"] == duration
    assert all(row["encrypted"] and not row["file"] for row in bursts)
    if withhold:
        assert call["encrypted"] and not call["file"]
        assert call["privacy_evidence"] == "all possible voice runs"
    else:
        assert call["encrypted"] is None and call["file"]


@pytest.mark.parametrize("missing,terminator", [(1, False), (2, False), (3, False), (1, True)])
def test_missing_clock_cycles(tmp_path, monkeypatch, missing, terminator):
    files = [(1, f.SOURCE, (missing + 2) * 360 / 1000)]
    [call], tx = _read(
        tmp_path,
        monkeypatch,
        [6, 12 + 6 * missing],
        [],
        files,
        terminator=12 if terminator else None,
    )
    if terminator or missing == 3:
        assert call.basis == "onset" and not call.voice_runs
        return
    [(start, stop)] = call.voice_runs
    assert start == pytest.approx(17400, abs=10)
    assert stop - start == pytest.approx((missing + 2) * 17280, abs=10)
    mark = {"type": "privacy header", "slot": 1, "protected": True}
    [(withheld, _)] = listen_dmr.voice_calls([call], [], tx, [(0.9, mark)])
    assert withheld.encrypted and not withheld.wav


def test_missing_clock_cycles_four_files(tmp_path, monkeypatch):
    cycles = [*range(6, 132, 6), 138, 144, 174, 180, *range(210, 246, 6), *range(270, 330, 6)]
    files = [(1, 2, 0.12), (1, 2, 11.52), (1, 2, 3.6), (1, 2, 0.12)]
    iq, tx = _input(monkeypatch, cycles, [], files)
    read = listen_dmr.read

    def observed(*args, **kwargs):
        rows, counts = read(*args, **kwargs)
        rows.append(
            (
                16.21375,
                "checked",
                {
                    "type": "voice link header",
                    "kind": "voice",
                    "slot": 1,
                    "colour": 5,
                    "source": 2,
                    "destination": 1,
                    "group": True,
                    "protected": True,
                    "parties": [],
                },
            )
        )
        return rows, counts

    monkeypatch.setattr(listen_dmr, "read", observed)
    first, joined, restricted, last = _harvest(tmp_path, monkeypatch, iq, tx)
    assert first["time_basis"] == "onset" and last["time_basis"] == "elapsed"
    assert "voice_runs" not in first and "voice_runs" not in last
    assert joined["seconds"] == 11.52 and joined["file"]
    assert joined["sample_offset"] == pytest.approx(17400, abs=10)
    assert sum(b - a for a, b in joined["voice_runs"]) == pytest.approx(11.52, abs=0.001)
    assert restricted["sample_offset"] == pytest.approx(777720, abs=10)
    assert restricted["encrypted"] and not restricted["file"]


def test_other_mode_keeps_elapsed(tmp_path, monkeypatch):
    files = [(1, 2, 0.36), (1, 2, 0.36)]
    calls, _ = _read(tmp_path, monkeypatch, [6, 54], [], files, mode="nxdn48")
    assert [(c.sample, c.basis) for c in calls] == [(0, "onset"), (17280, "elapsed")]

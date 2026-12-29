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


def _input(monkeypatch, first, second, files, *, offset=0, mode="dmr", header=False):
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
        return bursts

    iq = np.pad(f.dmr_iq(f.dmr_downlink(rng, slot(first), slot(second))), (offset, 0))
    tx = Transmission(offset, len(iq), offset, mode)

    def silent_files(command, folder, seconds):
        (folder / "calls").mkdir()
        (folder / "events").touch()
        log = []
        for n, (number, source, duration) in enumerate(files):
            target = f.TALKGROUP if source == f.SOURCE else 1
            log.append(f"SLOT {number} TGT={target} SRC={source}\n")
            path = folder / f"calls/{n}_TGT_{target}_SRC_{source}.wav"
            with wave.open(str(path), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", ""))
                wav.writeframes(bytes(round(16000 * duration)))
            os.utime(path, (n, n))
        (folder / "diagnostics").write_text("".join(log))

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


@pytest.mark.parametrize("seconds", [0.96, 0.54])
def test_dmr_padding_or_truncated_tail(tmp_path, monkeypatch, seconds):
    # Two 360 ms superframes, with 120 ms of decoder padding at either
    # end or a short final frame. Neither changes the observed start.
    calls, _ = _read(tmp_path, monkeypatch, [6, 12], [], [(1, 2, seconds)])
    assert calls[0].sample == pytest.approx(17400, abs=10)
    assert calls[0].seconds == seconds and calls[0].basis == "frame"


def test_dmr_padding_can_fit_neighbouring_lengths(tmp_path, monkeypatch):
    # 600 ms can be one padded frame or two with a truncated tail.
    calls, _ = _read(tmp_path, monkeypatch, [6, 30, 36], [], [(1, 2, 0.6)])
    assert calls[0].basis == "onset" and not calls[0].voice_runs


def test_dmr_padding_must_not_choose_shortest_end(tmp_path, monkeypatch):
    # Both one and two runs from the same start fit. A header excludes the
    # other start, but cannot identify the end of the file on its own.
    calls, _ = _read(tmp_path, monkeypatch, [6, 30], [], [(1, f.SOURCE, 0.6)], header=True)
    assert calls[0].basis == "link" and not calls[0].voice_runs


def test_dmr_padding_resolved_by_next_file(tmp_path, monkeypatch):
    calls, _ = _read(tmp_path, monkeypatch, [6, 30], [], [(1, 2, 0.6), (1, 2, 0.36)])
    assert [c.sample for c in calls] == pytest.approx([17400, 86520], abs=10)
    assert [len(c.voice_runs) for c in calls] == [1, 1]


def test_dmr_missed_sync_is_not_a_call_boundary(tmp_path, monkeypatch):
    calls, _ = _read(tmp_path, monkeypatch, [6, 18], [], [(1, 2, 0.36), (1, 2, 0.36)])
    assert [(c.sample, c.basis) for c in calls] == [(0, "onset"), (17280, "elapsed")]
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


@pytest.mark.parametrize("layout", ["joined", "link", "pause", "neighbours"])
def test_disjoint_voice_times(tmp_path, monkeypatch, layout):
    from airsweeper import listen_store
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
            stop=len(iq),
        )
        saved = json.loads(db.execute("SELECT fields FROM calls").fetchone()[0])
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


def test_other_mode_keeps_elapsed(tmp_path, monkeypatch):
    files = [(1, 2, 0.36), (1, 2, 0.36)]
    calls, _ = _read(tmp_path, monkeypatch, [6, 54], [], files, mode="nxdn48")
    assert [(c.sample, c.basis) for c in calls] == [(0, "onset"), (17280, "elapsed")]

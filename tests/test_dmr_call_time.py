"""Silent decoder files and invented downlink syncs on a known recording clock."""

import os
import wave

import numpy as np
import pytest

from airsweeper import listen_dmr
from airsweeper.listen import decoder
from airsweeper.listen.sync import Transmission
from airsweeper.synth import fourfsk as f


def _read(tmp_path, monkeypatch, first, second, files, *, offset=0, mode="dmr"):
    rng = np.random.default_rng(21)
    idle = f.dmr_data(f.DATA_IDLE, f.IDLE, f.BS_DATA)

    def slot(syncs):
        bursts = [idle] * 80
        for cycle in syncs:
            # Only A carries sync. No embedded link or checked header to locate the file.
            bursts[cycle] = f.dmr_superframe(rng, f.BS_VOICE)[0]
            for step in range(1, 6):
                bursts[cycle + step] = f.random_bits(rng, 264)
        return bursts

    iq = np.pad(f.dmr_iq(f.dmr_downlink(rng, slot(first), slot(second))), (offset, 0))
    tx = Transmission(offset, len(iq), offset, mode)

    def silent_files(command, folder, seconds):
        (folder / "calls").mkdir()
        (folder / "events").touch()
        log = []
        for n, (number, source, duration) in enumerate(files):
            log.append(f"SLOT {number} TGT=1 SRC={source}\n")
            path = folder / f"calls/{n}_TGT_1_SRC_{source}.wav"
            with wave.open(str(path), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", ""))
                wav.writeframes(bytes(round(16000 * duration)))
            os.utime(path, (n, n))
        (folder / "diagnostics").write_text("".join(log))

    monkeypatch.setattr(decoder, "run", silent_files)
    rows = None if offset else listen_dmr.read(iq, 48000)[0]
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


def test_joined_runs_keep_one_file_and_all_seconds(tmp_path, monkeypatch):
    files = [(1, 2, 0.72), (1, 2, 0.36)]
    calls, _ = _read(tmp_path, monkeypatch, [6, 30, 54], [], files)
    assert [c.sample for c in calls] == pytest.approx([17400, 155640], abs=10)


def test_ambiguous_runs_keep_elapsed(tmp_path, monkeypatch):
    files = [(1, 2, 0.36), (1, 2, 0.36)]
    calls, _ = _read(tmp_path, monkeypatch, [6, 30, 54], [], files)
    assert [(c.sample, c.basis) for c in calls] == [(0, "onset"), (17280, "elapsed")]


def test_other_mode_keeps_elapsed(tmp_path, monkeypatch):
    files = [(1, 2, 0.36), (1, 2, 0.36)]
    calls, _ = _read(tmp_path, monkeypatch, [6, 54], [], files, mode="nxdn48")
    assert [(c.sample, c.basis) for c in calls] == [(0, "onset"), (17280, "elapsed")]

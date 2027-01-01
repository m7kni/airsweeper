"""Untimed DSD events through harvest and SQLite, using noise and file markers."""

import json
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from airsweeper import listen, listen_store
from airsweeper.channel import Channel
from airsweeper.harvest import events
from airsweeper.harvest.calls import Calls
from airsweeper.listen import decoder, frames
from airsweeper.listen.bank import RATE
from airsweeper.listen.sync import Transmission
from airsweeper.model import Candidate, Span
from airsweeper.sigmf import Meta
from airsweeper.synth.scene import mix

HZ = 440_000_000


@pytest.mark.parametrize("shift,length", [(-1, 29496), (0, 29500), (1, 29504)])
def test_protected_header_assembly_uses_burst_ticks(tmp_path, monkeypatch, shift, length):
    from airsweeper import listen_dmr
    from airsweeper.synth.dmr_data import signalling_call

    meta = Meta("demo", "cf32_le", 200000, HZ, 200000, "2026-01-01T00:00:00Z", "demo")
    spans = (Span(0, 1),)
    iq = signalling_call(np.random.default_rng(5), private=True)[:RATE]
    channel = Channel(Candidate(HZ, HZ - 5000, HZ + 5000, HZ, 10, 0, 1, spans), RATE, iq, spans, 0)
    _, check, link = listen_dmr.read(iq, RATE)[0][0]
    headers = [(n / RATE, check, link) for n in (4800, 7680, 10560 + shift)]
    monkeypatch.setattr(listen_dmr, "read", lambda *a, **kw: (headers, (3, 0)))
    monkeypatch.setattr(listen, "decode", lambda *_: ([], []))
    monkeypatch.setattr(listen, "transmissions", lambda *_: [Transmission(0, RATE, 0, "dmr")])
    batch = list(events.voice(meta, channel, "dmr", tmp_path, tmp_path / meta.file, pcm=True))

    def assemble(first=0, stop=200000, extra=()):
        calls = Calls(meta, tmp_path)
        rows = calls.feed([*batch, *extra], first, stop)
        calls.finish()
        return [row for kind, row in rows if kind == "calls"]

    def summaries(rows):
        result = listen_dmr.summarise_headers([("calls", row) for row in rows], meta.rate_hz)
        return [row for _, row in result]

    bursts = assemble()
    assert [(r["sample_offset"], r["length_samples"]) for r in bursts] == [
        (20000, 5500),
        (32000, 5500),
        (44000, 5500),
    ]
    assert len(summaries(assemble(first=20025))) == 3
    assert len(summaries(assemble(stop=49475))) == 3
    assert len(summaries(bursts[:2])) == 2
    # An extra tick on the middle burst does not move either outer endpoint.
    extension = dict(bursts[1], sample_offset=37500, seconds=0.000125)
    extension.pop("_link_run")
    extended = assemble(extra=[("calls", extension)])
    assert extended[1]["length_samples"] == 5525
    assert len(summaries(extended)) == 3
    saved = summaries(bursts)
    assert len(saved) == 1
    assert saved[0]["length_samples"] == length
    assert saved[0]["seconds"] == saved[0]["duration_s"] == (7080 + shift) / RATE
    assert saved[0]["encrypted"] and not saved[0]["file"] and "_link_run" not in saved[0]
    assert saved[0]["burst"] is True  # one row of bursts and no call, whatever its length


@pytest.mark.parametrize("mode", ["dmr", "nxdn48"])
@pytest.mark.parametrize("verdict", ["ambiguous", "unique", "late", "both"])
def test_untimed_event(tmp_path, monkeypatch, mode, verdict):
    meta = Meta("demo", "cf32_le", RATE, HZ, 2 * RATE, "2026-01-01T00:00:00Z", "demo")
    spans = (Span(0, 2),)
    iq = mix([], HZ, RATE, 2, np.random.default_rng(1))
    channel = Channel(Candidate(HZ, HZ - 5000, HZ + 5000, HZ, 10, 0, 1, spans), RATE, iq, spans, 0)
    monkeypatch.setattr(
        listen, "transmissions", lambda iq, mode: [Transmission(0, len(iq), 0, mode)]
    )
    indication = "TGT: 2; SRC: 1; ENC;"
    repeated = verdict == "ambiguous"

    def markers(command, folder, seconds):
        (folder / "diagnostics").touch()
        (folder / "events").write_text(indication)
        (folder / "calls").mkdir()
        for n, source in enumerate((1, 1 if repeated else 3), 1):
            wav = folder / "calls" / f"{n}_TGT_2_SRC_{source}.wav"
            with wave.open(str(wav), "wb") as out:
                out.setparams((1, 2, 8000, 0, "NONE", ""))
                out.writeframes(bytes(16000))
            journal = folder / ".voice" / str(wav.stat().st_ino)
            journal.write_bytes(f"{n:08x}".encode() + b"\x01" + bytes([n]) * 9 * 50)

    ticks = []

    def encode(command, folder, seconds):
        with wave.open(command[command.index("-i") + 1], "rb") as raw:
            ticks.append(raw.getnframes())
        # The completed pass measures its clear audio through FFmpeg, so encode real MP3.
        subprocess.run(command, cwd=folder, stdin=subprocess.DEVNULL, check=True, timeout=30)

    monkeypatch.setattr(decoder, "run", markers)
    monkeypatch.setattr(listen, "run", encode)
    path = tmp_path / meta.file
    batch = list(events.voice(meta, channel, mode, tmp_path, path, pcm=True))
    first = batch
    if verdict in ("late", "both"):
        # A later read resolves the first call at the same onset.
        repeated = verdict == "both"
        if not repeated:
            indication = ""
        first = list(events.voice(meta, channel, mode, tmp_path, path, pcm=True))
    if repeated:
        assert [row["encrypted"] for _, row in first] == [None, None, True]
    assert {row.get("burst") for _, row in first} == {False if mode == "dmr" else None}
    calls = Calls(meta, tmp_path)
    rows = calls.feed(first, 0, RATE // 2)
    rows.extend(calls.feed(batch, RATE // 2, 2 * RATE))
    calls.finish()
    ambiguous = verdict == "ambiguous"
    assert sum(ticks) == (16000 if ambiguous else 8000)
    assert len(rows) == (3 if verdict == "both" else 2)
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        # Replacing overlapping intervals must keep both event identities.
        keys = None
        for stop in (2 * RATE, RATE + 1):
            listen_store.replace(
                db,
                run,
                tmp_path / "audio",
                rows,
                {"path": str(path)},
                frequency_hz=HZ,
                decoder=f"listen-{mode}",
                generation=1,
                stop=stop,
            )
            audio, *skips = db.execute(
                "SELECT event_key,source,encrypted,mp3,fields FROM calls ORDER BY encrypted"
            ).fetchall()
            current = {audio[0], *(row[0] for row in skips)}
            assert len(current) == len(rows)
            if keys is not None:
                assert keys == current
            keys = current
            for skip in skips:
                assert tuple(skip[1:4]) == ("1", 1, None)
            expected = (
                {"range", "onset"} if verdict == "both" else {"range" if ambiguous else "onset"}
            )
            assert {json.loads(row[4])["time_basis"] for row in skips} == expected
            assert audio[1] == ("1" if ambiguous else "3")
            assert json.loads(audio[4])["encrypted"] is None
            assert -120 < json.loads(audio[4])["audio_peak_dbfs"] < 0
            assert [f.bits[0] for f in frames.read(Path(audio[3]))] == (
                [1] * 50 if ambiguous else []
            ) + [2] * 50

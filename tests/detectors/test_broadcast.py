"""Broadcast FM and RDS, on synthetic signals only."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pytest

from airsweeper.catalogue import Observed
from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.base import IQ, Generator, fm, speech, unit
from airsweeper.synth.broadcast import STATION, mono_fm
from airsweeper.synth.radar import MICROPHONE_PLAIN
from airsweeper.synth.scene import Placement
from tests.harness import analyse, assert_named, evidence

NAMES = ("broadcast-fm",)
OWN = {"wfm", "rds"}
CENTRE = 100_000_000
RATE = 48_000.0


def _fm_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return fm(3_000 * speech(rng, round(seconds * RATE), RATE), RATE)


def _am_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return unit(1 + 0.8 * speech(rng, round(seconds * RATE), RATE).astype(complex))


def _carrier(rng: np.random.Generator, seconds: float) -> IQ:
    return np.ones(round(seconds * RATE), np.complex64)


PLAIN = (
    Generator("fm", RATE, 9_000.0, (0, 0), _fm_voice),
    Generator("am", RATE, 6_000.0, (0, 0), _am_voice),
    Generator("carrier", RATE, 200.0, (0, 0), _carrier),
)


def _surest(observations: tuple[Observed, ...]) -> Certainty:
    assert not [f.error for o in observations for f in o.findings if f.error]
    found = [f.evidence.certainty for o in observations for f in o.findings if f.evidence]
    return max(found, default=Certainty.UNKNOWN)


def test_stereo_is_measured_by_its_pilot() -> None:
    observed = assert_named("wfm", Certainty.MEASURED, detectors=NAMES)
    found = evidence(observed, "wfm")
    assert found is not None
    assert found.facts["stereo"] is True
    assert observed.named.type == "wfm"


def test_rds_is_decoded_and_keeps_the_station_name_out_of_the_facts() -> None:
    observed = assert_named("rds", Certainty.DECODED, detectors=NAMES)
    found = evidence(observed, "rds")
    assert found is not None
    assert float(found.facts["rds_blocks"]) >= 5
    assert not found.content
    assert STATION not in str(found)


def test_the_station_name_is_there_for_those_who_ask() -> None:
    place = Placement(generators()["rds"], CENTRE + 300_000, 25.0)
    seen = analyse([place], CENTRE, 1.5, detectors=NAMES, store_content_for=("wfm",))
    texts = [t for o in seen for f in o.findings if f.evidence for t in f.evidence.content]
    assert texts[:3] == [STATION, "PI FACE", "PTY 10"]
    assert any(text.startswith("RadioText TEST1") for text in texts)


def test_rds_checked_metadata():
    from airsweeper.detectors.broadcast import _aligned_blocks, metadata
    from airsweeper.synth.broadcast import _rds_bits

    _, _, good = _aligned_blocks(_rds_bits(16 * 104))
    assert metadata(good, include_text=True) == {
        "pi": "FACE",
        "pty": 10,
        "radiotext": "TEST1 RADIOTEXT ON AIRSWEEPER",
    }
    # A new PI, an AF list length followed by one VHF channel, then 2B with a text change.
    groups = [0xABCD, 0, 0xE101, 0, 0xABCD, 0x2800, 0xABCD, 0x4142, 0xABCD, 0x2811, 0xABCD, 0x4344]
    assert metadata(good + list(enumerate(groups, 64)), include_text=True) == {
        "pi": "ABCD",
        "pty": 0,
        "af_khz": [87600],
    }


def test_rds_reader_default_metadata():
    from airsweeper.detectors.broadcast import _aligned_blocks, metadata
    from airsweeper.synth.broadcast import _rds_bits

    _, _, good = _aligned_blocks(_rds_bits(16 * 104))
    assert "radiotext" not in metadata(good), "RadioText requires explicit content opt-in"


def _service_signal(monkeypatch):
    """Pilot and service data only. Put one invented FM alternative in each 0A group."""
    from airsweeper.synth import broadcast
    from airsweeper.synth.base import bits_of, crc

    original = broadcast._rds_bits

    def with_frequency(count):
        bits = original(count)
        data = bits_of(0xE101, 16)
        check = bits_of(crc(data, 0x1B9, 10) ^ 0x168, 10)
        for offset in range(52, count - 25, 208):
            bits[offset : offset + 26] = np.concatenate([data, check])
        return bits

    monkeypatch.setattr(broadcast, "_rds_bits", with_frequency)
    rate = int(broadcast.RATE)
    phase = 2 * np.pi * 19000 * np.arange(2 * rate) / rate
    multiplex = 6800 * np.sin(phase) + 3000 * broadcast._rds(2)[: len(phase)] * np.cos(3 * phase)
    return fm(multiplex, rate), rate


@pytest.mark.parametrize("selected", [(), ("other",), ("rds",), ("wfm",)])
def test_rds_reader_content(tmp_path, monkeypatch, caplog, capsys, selected):
    from functools import partial

    from airsweeper import config, listen, listen_store
    from airsweeper.listen.recordings import Cut

    iq, rate = _service_signal(monkeypatch)
    cut = Cut(
        tmp_path / "example.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        rate,
        CENTRE,
        rate,
        "ci8",
        128,
        0,
        None,
        (),
    )
    mode = "rds"
    read = partial(listen.decode_channel, cut, CENTRE, mode=mode, work=tmp_path, channel_rate=rate)
    if selected:
        settings = tmp_path / "config.toml"
        settings.write_text(f"[content]\nstore_for = {json.dumps(selected)}\n")
        read = partial(read, content=config.load(settings).content)
    batch = read(iq)
    assert not batch.calls and not batch.observations and not batch.positions
    (row,) = batch.messages
    assert row["passed"] and row["check"]
    data = row["decoded"]
    assert (data["pi"], data["pty"], data["af_khz"]) == ("FACE", 10, [87600])
    allowed = selected in (("rds",), ("wfm",))
    expected = "TEST1 RADIOTEXT ON AIRSWEEPER" if allowed else None
    assert data.get("radiotext") == expected
    assert "frame_hex" not in data
    if not allowed:
        assert "radiotext" not in json.dumps(row).lower()
    path = tmp_path / "private.db"
    with listen_store.run(path, {}) as store:
        listen_store.save_batch(store, tmp_path, {"path": str(cut.data)}, "example", vars(batch))
        db, _ = store
        text, fields, raw = db.execute(
            "SELECT text,fields,raw FROM messages WHERE passed=1"
        ).fetchone()
        assert raw is None and text == expected and json.loads(fields)["decoded"] == data
        assert db.execute("SELECT count(*) FROM search WHERE search MATCH 'RADIOTEXT'").fetchone()[
            0
        ] == int(allowed)
        if not allowed:
            assert "radiotext" not in "".join(db.iterdump()).lower()
    assert "RADIOTEXT" not in caplog.text + str(capsys.readouterr())
    assert not list(tmp_path.glob("*.mp3"))
    damaged = np.random.default_rng(8).permutation(iq)
    assert not read(damaged).messages


def test_rds_harvest_retention_is_not_content_opt_in(tmp_path, monkeypatch, capsys, caplog):
    import sqlite3
    from contextlib import closing

    from airsweeper.cli import main
    from airsweeper.synth.scene import write_scene

    iq, rate = _service_signal(monkeypatch)
    write_scene(tmp_path, "example", iq, CENTRE, rate)
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                f"{CENTRE}:180000:broadcast-fm",
                str(tmp_path / "example.sigmf-meta"),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert db.execute(
            "SELECT 1 FROM observations WHERE protocol='rds' AND json_extract(fields,'$.metadata_only')=1"
        ).fetchone()
        assert not db.execute("SELECT 1 FROM messages").fetchone()
        assert "radiotext" not in "".join(db.iterdump()).lower()
    assert "RADIOTEXT" not in caplog.text + str(capsys.readouterr())
    assert not (tmp_path / "audio").exists()


def test_mono_is_only_likely() -> None:
    mono = Generator("wfm", 480_000.0, 150_000.0, (0, 0), mono_fm)
    seen = analyse([Placement(mono, CENTRE + 300_000, 20.0)], CENTRE, 1.0, detectors=NAMES)
    assert _surest(seen) == Certainty.LIKELY


def test_noise_gives_nothing() -> None:
    assert _surest(analyse([], CENTRE, 2.0, detectors=NAMES)) == Certainty.UNKNOWN


def test_other_signals_are_not_broadcast() -> None:
    others = [g for g in generators().values() if g.type not in OWN and g.type != "radar-l"]
    others = [g for g in others if g.width_hz > 20_000]
    others += [MICROPHONE_PLAIN, *PLAIN]
    places = [Placement(g, CENTRE - 900_000 + 230_000 * i, 20.0) for i, g in enumerate(others[:8])]
    seen = analyse(places, CENTRE, 1.0, detectors=NAMES)
    assert len(seen) >= len(places)
    assert _surest(seen) < Certainty.MEASURED


def test_five_blocks_can_begin_at_any_offset_word() -> None:
    from airsweeper.detectors.broadcast import _aligned_blocks
    from airsweeper.synth.broadcast import _rds_bits

    bits = _rds_bits(8 * 26)
    for start in range(0, 4 * 26, 26):
        window = bits[start : start + 5 * 26].copy()
        longest, _, found = _aligned_blocks(window)
        assert (longest, len(found)) == (5, 5)
        window[47] ^= 1
        assert _aligned_blocks(window)[0] < 5


def test_short_cut_requires_a_checked_run() -> None:
    from airsweeper.channel import Channel
    from airsweeper.detectors.base import Context
    from airsweeper.detectors.broadcast import BroadcastFm
    from airsweeper.model import Candidate, Span

    reader = BroadcastFm()
    rng = np.random.default_rng(59)
    for kind in ("rds", "wfm"):
        g = generators()[kind]
        rate = int(g.rate_hz)
        wave = g.make(rng, 0.32)
        x = wave[rate // 20 : rate // 5]
        spans = (Span(0, len(x) / rate),)
        c = Candidate(0, CENTRE - 90000, CENTRE + 90000, CENTRE, 20, -30, 1, spans)
        assert reader.wants(c)
        for y, expected in [
            (x, kind == "rds"),
            (rng.permutation(x), False),
            (x[: rate // 10], False),
            (
                (x * np.exp(2j * np.pi * 30000 * np.arange(x.size) / rate)).astype(np.complex64),
                False,
            ),
        ]:
            ch = Channel(c, rate, y, (Span(0, len(y) / rate),), 0.001)
            hits = list(reader.examine(ch, Context(CENTRE, rate, len(y) / rate)))
            assert [h.type for h in hits] == (["rds"] if expected else [])
            if hits:
                assert hits[0].certainty == Certainty.DECODED
                assert int(hits[0].facts["rds_blocks"]) >= 5

"""Private speaker data through the viewer and its local search copy. No speech."""

import json
import os
import subprocess
from types import SimpleNamespace

import numpy as np
import psycopg
import pytest
from psycopg.rows import dict_row

from airsweeper import cli, listen_profiles
from airsweeper.listen_speakers import Speakers
from airsweeper.synth.base import random_bits
from airsweeper.viewer import files
from airsweeper.viewer.errors import Problem
from tests.viewer.data import AUDIO, Recording, calls, voices
from tests.viewer.test_calls import ask, client, database, group, keys, world
from tests.viewer.test_edits import change
from tests.viewer.test_refresh import load

__all__ = ["client", "database", "world"]
pytestmark = pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs ParadeDB")
VOICES = "/api/v1/calls/voices"


def test_voice_contract(client):
    reply = client.get(VOICES)
    assert reply.status_code == 200
    assert isinstance(reply.json()["available"], bool)


@pytest.fixture
def private(world):
    pg = world.pg
    voices.prepare(pg)
    pg.execute("""REVOKE ALL ON radio.voice_profile,radio.voice_policy,radio.voice_source FROM example_read,example_edit;
        GRANT SELECT ON radio.voice_policy,radio.voice_turn,radio.voice_forgotten TO example_read,example_edit;
        GRANT SELECT(id,freq_hz,protocol,name) ON radio.voice_profile TO example_read,example_edit;
        GRANT UPDATE(name),DELETE ON radio.voice_profile TO example_edit;
        GRANT UPDATE(revision,enabled,exclude_hz,exclude_protocols) ON radio.voice_policy TO example_edit""")
    return world


def test_named_turns_are_private(private, client):
    key = keys(private)["ex-night-early.mp3"]
    profiles = voices.seed(private.pg, key)
    profile = str(next(number for (number,) in profiles if number))
    assert client.post(VOICES, json={"profile": profile, "name": "Example blue"}).status_code == 200
    call = next(c for c in ask(client, key)["calls"] if c["key"] == key)
    assert call["turns"] == [
        {
            "label": "speaker 1",
            "first_sample": 0,
            "stop_sample": 48000,
            "profile": profile,
            "name": "Example blue",
        },
        {
            "label": "speaker 2",
            "first_sample": 48000,
            "stop_sample": 96000,
            "profile": None,
            "name": None,
        },
    ]
    for route in ("search?kind=call", "calls/conversations", "catalogue"):
        response = client.get(f"/api/v1/{route}")
        assert response.status_code == 200
        assert all(value not in response.text for value in ("Example blue", profile, "exemplar"))
    private.pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (key,))
    assert "turns" not in next(c for c in ask(client, key)["calls"] if c["key"] == key)


@pytest.fixture
def compare(private, monkeypatch):
    folder = private.folder
    dsn = folder / "writer.dsn"
    dsn.write_text(private.pg.info.dsn)
    dsn.chmod(0o600)
    settings = folder / "speech.toml"
    # Pass opaque row labels instead of media. Only invented unit vectors and
    # half-open detector intervals enter the conversation and profile code.
    axis = random_bits(np.random.default_rng(3), 256).astype(float)
    axis /= np.linalg.norm(axis)
    other = (axis == 0).astype(float)
    other /= np.linalg.norm(other)
    spans = {
        "ex-night-early.mp3": [(0, 32000, axis), (32000, 64000, other)],
        "ex-night-late.mp3": [(0, 64000, axis)],
    }
    by_key = {}

    async def row_label(self, key, recording):
        label = by_key[key]
        assert label in spans, "an excluded row reached measurement"
        return SimpleNamespace(data=label.encode(), space=SimpleNamespace(free=lambda: None))

    monkeypatch.setattr(files.Files, "audio", row_label)
    monkeypatch.setattr(Speakers, "measure", lambda self, label: spans[label.decode()])

    def run(options=""):
        by_key.update({value: name for name, value in keys(private).items()})
        settings.write_text('[speakers]\nmodel="local"\nten_vad="local"\n' + options)
        return cli.main(
            [
                "listen",
                "speakers",
                "--config",
                str(settings),
                "--dsn-file",
                str(dsn),
                "--root",
                f"{AUDIO}={folder}",
            ]
        )

    return run, spans


def test_physical_call_lock(private):
    """A replacement must not change the checked call before the turns are saved."""
    pg = private.pg
    group_id, event = pg.execute(
        """SELECT m.conversation,e.id FROM radio.hot_event e
        JOIN radio.conversation_members m ON m.call=e.id WHERE e.event_key=%s""",
        (keys(private)["ex-night-early.mp3"],),
    ).fetchone()
    lock = "SELECT id FROM radio.hot_event WHERE id=%s FOR UPDATE NOWAIT"
    with psycopg.Connection[dict].connect(pg.info.dsn, row_factory=dict_row) as writer:
        policy = writer.execute("SELECT * FROM radio.voice_policy").fetchone()
        rows = listen_profiles._calls(writer, group_id, policy, lock=True)
        assert event in [row["id"] for row in rows]
        with pytest.raises(psycopg.errors.LockNotAvailable), pg.transaction():
            pg.execute(lock, (event,))
    assert pg.execute(lock, (event,)).fetchone() == (event,)


def test_speaker_sync_cli(private, client, compare):
    run, _ = compare
    assert run() == 0
    key = keys(private)["ex-night-early.mp3"]
    turns = next(c for c in ask(client, key)["calls"] if c["key"] == key)["turns"]
    assert [(t["label"], t["first_sample"], t["stop_sample"]) for t in turns] == [
        ("speaker 1", 0, 32000),
        ("speaker 2", 32000, 64000),
    ]
    # Both calls are grouped. The matching short turn inherits the earlier long
    # turn's profile; the other short turn does not seed one of its own.
    earlier = keys(private)["ex-night-late.mp3"]
    first = next(c for c in ask(client, key)["calls"] if c["key"] == earlier)["turns"][0]
    assert turns[0]["profile"] == first["profile"] is not None
    assert turns[1]["profile"] is None
    assert list(_profiles(private)) == [first["profile"]]


NIGHT_HZ = 451_100_000


def _extra(private, spans):
    another = Recording("more", "EX-Extra", calls.DAY, NIGHT_HZ)
    for name, mode, offset, size, second in [
        ("match", "nfm", 0, 40000, 1),
        ("short", "nfm", 0, 39999, 60),
        ("different", "nfm", 1, 48000, 120),
        ("other", "am", 0, 48000, 180),
    ]:
        file = name + ".mp3"
        another.add("calls", mode, second, offset, seconds=4, status="audio", file=file)
        spans[file] = [(8000, 8000 + size, spans["ex-night-late.mp3"][0][2])]
    load(private, another)
    group(private)


def test_audio_failures_leave_calls_pending(private, compare, monkeypatch, capsys):
    run, spans = compare
    _extra(private, spans)
    missing = keys(private)["ex-night-early.mp3"]
    corrupt = keys(private)["match.mp3"]
    audio = files.Files.audio
    measure = Speakers.measure

    async def read(self, key, recording):
        if key == missing:
            raise Problem("file_missing", "private detail", 404)
        return await audio(self, key, recording)

    def decode(self, label):
        if label == b"match.mp3":
            raise subprocess.CalledProcessError(1, "ffmpeg")
        return measure(self, label)

    def done():
        return {
            key
            for (key,) in private.pg.execute(
                "SELECT event_key FROM radio.voice_turn JOIN radio.event ON event_id=id"
            )
        }

    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(files.Files, "audio", read)
        patch.setattr(Speakers, "measure", decode)
        assert run() == 1
    completed = done()
    assert keys(private)["ex-night-late.mp3"] in completed, "lost valid call"
    assert keys(private)["other.mp3"] in completed
    assert not {missing, corrupt} & completed
    report = capsys.readouterr()
    assert json.loads(report.out)["errors"] == {"file_missing": 1, "invalid_audio": 1}
    assert "private detail" not in report.err
    assert run() == 0
    assert {missing, corrupt} <= done()


def test_inference_failure_is_not_silence(private, compare, monkeypatch, capsys):
    run, _ = compare

    def broken(self, label):
        raise RuntimeError("private detail")

    monkeypatch.setattr(Speakers, "measure", broken)
    assert run() == 1
    assert "Speaker comparison stopped (RuntimeError)" in capsys.readouterr().err
    assert private.pg.execute("SELECT count(*) FROM radio.voice_turn").fetchone() == (0,)


def test_edited_conversation_turns(private, client, compare):
    run, samples = compare
    _extra(private, samples)
    assert run() == 0
    names = keys(private)
    earlier, later = names["match.mp3"], names["short.mp3"]

    def item(key):
        return next(row for row in ask(client, key)["calls"] if row["key"] == key)

    anchor = item(earlier)
    before = anchor["turns"][0]
    assert before["profile"]
    assert item(later)["turns"][0]["label"] == before["label"]
    pair = {"key": earlier, "recording": anchor["recording"]}
    change(client, "boundary", pair, later, was=None, confirm=True)
    rows = {row["key"]: row for row in ask(client, earlier)["calls"]}
    assert "turns" in rows[later], "hand join lost speaker turns"
    first, second = (rows[k]["turns"][0] for k in (earlier, later))
    assert first["profile"] == before["profile"]
    assert first["label"] != second["label"]
    assert item(later)["turns"][0] == second
    change(client, "boundary", "start", later, was=pair)
    assert item(earlier)["turns"][0] == before
    assert item(later)["turns"][0]["first_sample"] == 8000
    # A new automatic grouping cannot inherit stale turns left in the projection.
    private.pg.execute("UPDATE radio.voice_turn SET conversation='replaced'")
    assert "turns" not in item(later)


def test_voice_matching_partitions(private, client, compare):
    run, samples = compare
    assert run() == 0
    first = keys(private)["ex-night-late.mp3"]
    turn = next(c for c in ask(client, first)["calls"] if c["key"] == first)["turns"][0]
    assert turn["profile"] is not None
    assert (
        client.post(VOICES, json={"profile": turn["profile"], "name": "Example violet"}).status_code
        == 200
    )
    _extra(private, samples)
    assert run() == 0
    key = keys(private)

    def profile(file):
        k = key[file + ".mp3"]
        return next(c for c in ask(client, k)["calls"] if c["key"] == k)["turns"][0]

    assert profile("match")["profile"] == turn["profile"]
    assert profile("match")["name"] == "Example violet"
    assert profile("short")["profile"] is None
    others = {profile("different")["profile"], profile("other")["profile"]}
    assert len(others) == 2 and not others.intersection({None, turn["profile"]})
    assert run() == 0
    assert private.pg.execute("SELECT count(*) FROM radio.voice_profile").fetchone() == (3,)


def _profiles(private):
    return {
        str(profile): (hz, protocol)
        for profile, hz, protocol in private.pg.execute(
            "SELECT id,freq_hz,protocol FROM radio.voice_profile"
        )
    }


def test_voice_exclusions(private, client, compare):
    run, samples = compare
    assert client.get(VOICES).json()["enabled"] is True
    # Any attempted measurement while excluded would fail the row-label stub.
    saved = samples.copy()
    samples.clear()
    for scope in ({}, {"protocol": "nfm"}, {"freq_hz": NIGHT_HZ}):
        assert client.post(VOICES, json={"enabled": False, **scope}).status_code == 200
        assert run() == 0 and not _profiles(private)
        assert client.post(VOICES, json={"enabled": True, **scope}).status_code == 200
    for option in ("enabled=false", 'exclude_protocols=["nfm"]', f"exclude_hz=[{NIGHT_HZ}]"):
        assert run(option) == 0 and not _profiles(private)
    samples.update(saved)
    assert run() == 0
    assert list(_profiles(private).values()) == [(NIGHT_HZ, "nfm")]
    key = keys(private)["ex-night-late.mp3"]
    assert client.post(VOICES, json={"enabled": False, "protocol": "nfm"}).status_code == 200
    assert not any(c.get("turns") for c in ask(client, key)["calls"])
    assert run() == 0
    assert client.get(VOICES).json()["exclude_protocols"] == ["nfm"]


def test_voice_purge(private, client, compare):
    run, samples = compare
    _extra(private, samples)
    assert run() == 0
    before = _profiles(private)
    profile = next(key for key, value in before.items() if value == (NIGHT_HZ, "nfm"))
    for invalid in (
        {"purge": "all", "freq_hz": NIGHT_HZ},
        {"purge": "channel"},
        {"enabled": 0},
        {"enabled": False, "freq_hz": True},
    ):
        assert client.post(VOICES, json=invalid).status_code == 400
    assert _profiles(private) == before
    assert client.post(VOICES, json={"purge": "profile", "profile": profile}).status_code == 200
    assert set(_profiles(private)) == set(before) - {profile}
    assert client.post(VOICES, json={"purge": "channel", "freq_hz": NIGHT_HZ}).status_code == 200
    assert list(_profiles(private).values()) == [(NIGHT_HZ + 12500, "nfm")]
    assert client.post(VOICES, json={"purge": "all"}).status_code == 200
    assert not _profiles(private)
    assert run('version="next"') == 0 and not _profiles(private)
    assert set(samples) <= keys(private).keys()


def test_voice_policy_clock_and_replay(private, client, compare):
    run, _ = compare
    pg = private.pg

    def clock():
        return pg.execute("SELECT revision FROM radio.voice_policy").fetchone()[0]

    def snapshot():
        return pg.execute(
            "SELECT event_id,ordinal,profile,xmin::text FROM radio.voice_turn ORDER BY 1,2"
        ).fetchall()

    assert clock() == 0 and run() == 0
    first = snapshot()
    assert first and _profiles(private)
    assert run() == 0 and snapshot() == first and clock() == 0
    assert client.post(VOICES, json={"enabled": False}).status_code == 200
    assert clock() == 1 and run() == 0 and snapshot() == first
    assert client.post(VOICES, json={"purge": "all"}).status_code == 200
    assert clock() == 2 and not _profiles(private)
    assert client.post(VOICES, json={"enabled": True}).status_code == 200
    assert clock() == 3 and run('version="after"') == 0
    assert not _profiles(private)
    # Replacement can change internal event numbers. Suppression is keyed by
    # the recording and the call interval, not by the old row number.
    load(private, calls.recordings()[-1], version="replayed")
    group(private)
    assert run('version="replayed"') == 0
    assert not _profiles(private) and clock() == 3
    assert pg.execute("SELECT count(*) FROM radio.voice_forgotten").fetchone() == (2,)


@pytest.mark.parametrize("replace_first", [False, True])
def test_voice_deletion_survives_new_boundaries(private, client, compare, replace_first):
    run, samples = compare
    shared, single = "ex-night-early.mp3", "ex-night-late.mp3"
    # The first speaker on the shared call is the only speaker on the other call.
    a, b = (segment[2] for segment in samples[shared])
    samples[shared] = [(0, 48000, a), (48000, 96000, b)]
    assert run() == 0

    def detail(file):
        key = keys(private)[file]
        return next(c for c in ask(client, key)["calls"] if c["key"] == key)

    keep, remove = (turn["profile"] for turn in detail(shared)["turns"])
    assert keep and remove and keep != remove
    assert client.post(VOICES, json={"profile": keep, "name": "Example green"}).status_code == 200

    def replace():
        night = calls.recordings()[-1]
        night.rows.pop()
        night.add("calls", "nfm", 1803, 8, seconds=7, status="audio", file=shared)
        load(private, night, version="new boundaries")
        group(private)

    original = keys(private)[shared]
    if replace_first:
        replace()
    assert client.post(VOICES, json={"purge": "profile", "profile": remove}).status_code == 200
    if not replace_first:
        replace()
    assert keys(private)[shared] != original
    del samples[shared]  # The audio gate must not open the overlapping call again.
    assert run() == 0
    assert detail(shared)["voice_matching_off"] is True
    assert "turns" not in detail(shared)
    assert detail(single)["turns"][0]["name"] == "Example green"
    assert list(_profiles(private)) == [keep]
    # The forgotten neighbour cannot keep the other call pending indefinitely.
    del samples[single]
    assert run() == 0
    assert detail(single)["turns"][0]["name"] == "Example green"


def test_voice_purge_during_measurement(private, client, compare, monkeypatch):
    run, samples = compare

    opened = []

    def interrupt(self, label):
        opened.append(label)
        assert client.post(VOICES, json={"purge": "all"}).status_code == 200
        return samples[label.decode()]

    monkeypatch.setattr(Speakers, "measure", interrupt)
    assert run() == 0
    assert opened == [b"ex-night-late.mp3"]
    assert not _profiles(private)

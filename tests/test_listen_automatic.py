"""Exercise the harvest writer, automatic search and version history without model files."""

import json
import sqlite3
import subprocess
from contextlib import closing

import numpy as np
import pytest

from airsweeper import (
    cli,
    listen_automatic,
    listen_conversations,
    listen_search,
    listen_store,
    listen_transcribe,
)
from tests import test_listen_search
from tests.test_web_conversations import API, _client

postgres = test_listen_search.postgres


@pytest.fixture
def automatic(tmp_path, monkeypatch):
    file = tmp_path / "speech.toml"
    file.write_text(f"""[speech]
python="python"
directory="weights"
version="general-v1"
batch_size=2
[speech.airband]
model="specialist"
version="special-v1"
endpoint="http://127.0.0.1:9999/transcribe"
[gpu]
lock="{tmp_path}/card"
""")
    path = tmp_path / "harvest.db"
    rows = []
    for i, mode in enumerate(["airband-am", "dmr", "military-am", "business-fm"]):
        name = f"{i}.mp3"
        (tmp_path / name).write_bytes(bytes([i]))
        rows.append(
            (
                "calls",
                {
                    "mode": mode,
                    "utc": f"2025-01-01T00:00:0{i}Z",
                    "frequency_hz": 120000000 + i,
                    "file": name,
                    "status": "audio",
                    "seconds": 32 if i == 1 else 2,
                    "encrypted": i == 3,
                },
            )
        )
    with listen_store.run(path, {}, "harvest") as (db, run):
        listen_store.write(db, run, tmp_path, rows)
    check_output = subprocess.check_output
    monkeypatch.setattr(
        subprocess,
        "check_output",
        lambda cmd, **k: b"16000" if cmd[0] == "nvidia-smi" else check_output(cmd, **k),
    )
    monkeypatch.setattr(
        listen_transcribe, "_pcm", lambda b, r: np.full(r * (32 if b[0] == 1 else 2), b[0])
    )

    def decode(python, directory, samples):
        return [
            {"start": 0, "end": 1, "confidence": 0.8, "text": "orange" if a[0] != 2 else ""}
            for a in samples
        ]

    monkeypatch.setattr(listen_automatic, "decode_batch", decode)

    def request(endpoint, model, mp3):
        return {
            "text": "yellow",
            "language": "en",
            "segments": [
                {"text": "yellow", "start": 0, "end": 1, "avg_logprob": -0.1, "no_speech_prob": 0.2}
            ],
        }

    monkeypatch.setattr(listen_transcribe, "_request", request)
    return path, file, ["listen", "transcribe", "--database", str(path), "--config", str(file)]


@pytest.mark.parametrize("backend", ["cohere", "parakeet"])
def test_single_decode(automatic, monkeypatch, backend):
    from types import SimpleNamespace

    from airsweeper.listen_cohere import Cohere
    from airsweeper.listen_parakeet import Parakeet

    path, file, args = automatic
    settings = (
        'python="python"\nparakeet="second"\nverifier_version="b"' if backend == "cohere" else ""
    )
    file.write_text(f'''[speech]
backend="{backend}"
directory="weights"
version="a"
{settings}
[gpu]
lock="{file.parent}/card"
''')
    rates = []
    monkeypatch.setattr(
        listen_transcribe, "_pcm", lambda data, rate=8000: rates.append(rate) or np.ones(2 * rate)
    )
    monkeypatch.setattr(listen_transcribe, "_heard", lambda audio: True)
    monkeypatch.setattr(Parakeet, "_decode", lambda self, x: SimpleNamespace(text=""))
    monkeypatch.setattr(
        Cohere,
        "decode",
        lambda self, xs: [{"text": "", "start": 0, "end": 0, "confidence": 0}] * len(xs),
    )
    for _ in range(2):
        assert cli.main([*args, "--call", "1"]) == 0
    assert rates == [16000]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT call,status FROM call_transcripts").fetchall() == [
            (1, "speech_not_understood")
        ]


@pytest.mark.parametrize("ending", ["silent", "incomplete", "loop"])
def test_automatic_tail(automatic, monkeypatch, ending):
    path, _, args = automatic

    def decode(python, directory, samples):
        return [
            {"text": "orange", "start": 0, "end": 1, "confidence": 0.9, "complete": True},
            {
                "text": {"silent": "", "incomplete": "unfinished", "loop": "go " * 12}[ending],
                "start": 0,
                "end": 1,
                "confidence": 0,
                "complete": ending == "loop",
            },
        ]

    monkeypatch.setattr(listen_automatic, "decode_batch", decode)
    code = cli.main([*args, "--call", "2"])
    with closing(sqlite3.connect(path)) as db:
        result = db.execute("SELECT text,quality,failure FROM automatic_transcripts").fetchone()
    if ending == "silent":
        assert result == ("orange", 0.9, None)
        assert code == 0
    else:
        assert result == (None, None, "invalid_response")
        assert code == 1


def test_automatic_model_survives_verified_run(postgres, automatic):
    pg, _ = postgres
    path, _, args = automatic
    listen_search.initialise(pg)
    assert cli.main(args) == 0
    listen_search.sync(pg, path)
    with listen_store.run(path, {"directory": "weights", "version": "cpu"}, "transcribe"):
        pass
    listen_search.sync(pg, path)
    assert pg.execute("SELECT model FROM radio.transcript_model ORDER BY model").fetchall() == [
        ("cohere-transcribe-2",),
        ("specialist",),
    ]


def test_ten_vad_overlap(automatic, monkeypatch):
    import sys
    from types import SimpleNamespace

    from airsweeper.synth.base import fm

    path, file, args = automatic
    model = file.parent / "offline.onnx"
    model.touch()
    file.write_text(
        file.read_text().replace("[speech]", f'[speech]\nbackend="automatic"\nten_vad="{model}"')
    )
    rate = 16000
    audio = fm(np.full(32 * rate, 540.0), rate).real
    audio[23 * rate : 25 * rate] = 0
    monkeypatch.setattr(listen_transcribe, "_pcm", lambda data, r: audio)

    class Detector:
        def __init__(self, config, buffer_size_in_seconds):
            assert config.ten_vad.model == str(model)
            self.frames = []
            self.results = []

        def accept_waveform(self, x):
            self.frames.append(x)

        def flush(self):
            np.testing.assert_array_equal(np.concatenate(self.frames), audio)
            self.results = [
                SimpleNamespace(start=i * rate, samples=audio[i * rate : j * rate])
                for i, j in [(0, 23), (25, 32)]
            ]

        def empty(self):
            return not self.results

        @property
        def front(self):
            return self.results[0]

        def pop(self):
            self.results.pop(0)

    monkeypatch.setitem(
        sys.modules,
        "sherpa_onnx",
        SimpleNamespace(
            VadModelConfig=lambda: SimpleNamespace(ten_vad=SimpleNamespace()),
            VoiceActivityDetector=Detector,
        ),
    )

    def decode(python, folder, samples):
        left, right = samples
        np.testing.assert_array_equal(left, audio[: 25 * rate])
        np.testing.assert_array_equal(right, audio[23 * rate :])
        return [
            {"text": "one", "start": 1, "end": 2, "confidence": 0.9},
            {"text": "two", "start": 2, "end": 3, "confidence": 0.8},
        ]

    monkeypatch.setattr(listen_automatic, "decode_batch", decode)
    assert cli.main([*args, "--call", "2"]) == 0
    with closing(sqlite3.connect(path)) as db:
        text, parts = db.execute("select text,segments from automatic_transcripts").fetchone()
    assert text == "one two"
    assert [part["start"] for part in json.loads(parts)] == [1, 25]


def test_nano_word_times(automatic, monkeypatch):
    path, file, args = automatic
    file.write_text(
        file.read_text().replace(
            "[speech]",
            '[speech]\nbackend="automatic"\nmodel="cohere-transcribe-2-nano"\nword_timestamps=true',
        )
    )

    def decode(python, folder, samples, *, word_timestamps):
        assert word_timestamps
        return [
            {
                "text": "one two",
                "start": 2,
                "end": 30,
                "confidence": 0.9,
                "complete": True,
                "words": [
                    {"text": "one", "start": 2, "end": 3},
                    {"text": "two", "start": 28.2, "end": 28.9},
                ],
            },
            {
                "text": "two three",
                "start": 0,
                "end": 4,
                "confidence": 0.8,
                "complete": True,
                "words": [
                    {"text": "two", "start": 0.2, "end": 0.9},
                    {"text": "three", "start": 2, "end": 3},
                ],
            },
        ]

    monkeypatch.setattr(listen_automatic, "decode_batch", decode)
    assert cli.main([*args, "--call", "2"]) == 0
    with closing(sqlite3.connect(path)) as db:
        model, text, parts = db.execute(
            "select model,text,segments from automatic_transcripts"
        ).fetchone()
    assert (model, text) == ("cohere-transcribe-2-nano", "one two three")
    assert [(p["text"], p["start"], p["end"]) for p in json.loads(parts)] == [
        ("one", 2, 3),
        ("two", 28.2, 28.9),
        ("three", 30, 31),
    ]


def test_protocol_hint(automatic, monkeypatch):
    _, file, args = automatic
    file.write_text(
        file.read_text().replace(
            "[speech.airband]",
            '[speech.airband]\nprotocols=["military-am"]\nprompt="test vocabulary"',
        )
    )
    sent = []

    def request(endpoint, model, mp3, *, prompt):
        sent.append((mp3, prompt))
        return {"text": "", "segments": []}

    monkeypatch.setattr(listen_transcribe, "_request", request)
    assert cli.main(args) == 0
    assert sent == [(bytes([2]), "test vocabulary")]


def test_automatic_history_search_and_replacement(automatic, tmp_path, capsys):
    path, file, args = automatic
    assert cli.main(args) == 0
    with closing(listen_store._open(path)) as db:
        assert [
            tuple(row)
            for row in db.execute("select call,count(*) from automatic_transcripts group by call")
        ] == [(1, 2), (2, 1), (3, 2)]
        assert db.execute(
            "select quality from automatic_transcripts where call=1 and model='specialist'"
        ).fetchone()[0] == pytest.approx(0.8)
        assert (
            db.execute("select quality from automatic_transcripts where text is null").fetchone()[0]
            is None
        )
        assert (
            json.loads(
                db.execute("select segments from automatic_transcripts where call=2").fetchone()[0]
            )[1]["start"]
            == 28
        )
        text = db.execute("select text from automatic_document where call=1").fetchone()[0]
        assert text.startswith("automatic, may contain mistakes") and text.index(
            "yellow"
        ) < text.index("orange")
        for term in ("yellow", "orange"):
            assert sum(r["call"] == 1 for r in listen_conversations._search(db, term)) == 1
            with _client(tmp_path, conversation_database=path.name) as client:
                items = client.get(API, params={"words": term}).json()["items"]
                assert (
                    sum(part["transcript"] == text for item in items for part in item["parts"]) == 1
                )
        # Issue 328: a transcript is stored beside the call and never changes it.
        assert "transcript" not in json.loads(next(listen_search._rows(db, "calls"))[10])
        file.write_text(file.read_text().replace("general-v1", "general-v2"))
        assert cli.main([*args, "--call", "1"]) == 0
        assert cli.main([*args, "--call", "1"]) == 0
        assert sorted(
            row[0] for row in db.execute("select version from automatic_transcripts where call=1")
        ) == ["general-v1", "general-v2", "special-v1"]
        db.execute("update calls set encrypted=1 where id=1")
        assert (
            db.execute("select count(*) from automatic_transcripts where call=1").fetchone()[0] == 0
        )
        assert db.execute("select count(*) from automatic_document where call=1").fetchone()[0] == 0
    out, err = capsys.readouterr()
    assert "orange" not in out + err and "yellow" not in out + err


def test_independent_retries_and_lock(automatic, monkeypatch):
    import fcntl

    path, file, args = automatic
    with (file.parent / "card").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert cli.main(args) == 1

    def timeout(endpoint, model, mp3):
        if mp3 == bytes([0]):
            raise TimeoutError
        return {"text": "spare", "segments": []}

    monkeypatch.setattr(listen_transcribe, "_request", timeout)
    for _ in range(3):
        assert cli.main(args) == 1
    assert cli.main(args) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "select call,attempts from automatic_transcripts where failure='timeout'"
        ).fetchall() == [(1, 3)]
        assert (
            db.execute(
                "select count(*) from automatic_transcripts where failure is null and attempts=1"
            ).fetchone()[0]
            == 4
        )
        assert (
            "orange" in db.execute("select text from automatic_document where call=1").fetchone()[0]
        )
        monkeypatch.setattr(
            listen_transcribe, "_request", lambda *a: {"text": "fixed", "segments": []}
        )
        assert cli.main([*args, "--call", "1"]) == 0
        assert (
            "fixed" in db.execute("select text from automatic_document where call=1").fetchone()[0]
        )
    file.write_text(file.read_text().replace("127.0.0.1", "example.org"))
    assert cli.main(args) == 1


def test_automatic_watcher_backs_off_per_model(automatic, monkeypatch):
    path, file, args = automatic
    file.write_text(file.read_text().replace("[speech]", '[speech]\nbackend="automatic"'))
    now = 0
    calls = []

    class StopWatching(Exception):
        pass

    def poll(seconds):
        nonlocal now
        now += seconds
        if now > 225:
            raise StopWatching

    def request(endpoint, model, mp3):
        calls.append((mp3[0], now))
        if mp3[0] == 2:
            raise listen_transcribe.RequestFailure(422)
        raise TimeoutError

    monkeypatch.setattr(listen_transcribe, "_request", request)
    monkeypatch.setattr(listen_transcribe.time, "sleep", poll)
    monkeypatch.setattr(listen_transcribe.time, "monotonic", lambda: now)
    with pytest.raises(StopWatching):
        cli.main([*args, "--watch"])
    assert [t for key, t in calls if key == 2] == [0]
    first, second, third = [t for key, t in calls if key == 0]
    assert first == 0 and 60 <= second <= 75 and 120 <= third - second <= 135
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT call,attempts FROM automatic_transcripts WHERE failure IS NULL ORDER BY call"
        ).fetchall() == [(1, 1), (2, 1), (3, 1)]
    assert cli.main([*args, "--call", "3"]) == 1
    assert calls[-1] == (2, now)


def test_search_replica_indexes_both_readings(postgres, automatic, tmp_path):
    pg, dsn = postgres
    path, _, args = automatic
    listen_search.initialise(pg)
    listen_search.sync(pg, path)
    assert cli.main(args) == 0
    listen_search.sync(pg, path)
    assert listen_search.sync(pg, path)[1:] == [0, 0]
    assert pg.execute("select count(*) from radio.document where part='transcript'").fetchone() == (
        3,
    )
    with _client(tmp_path, conversation_dsn_file=str(dsn)) as client:
        for word in ("yellow", "orange"):
            items = client.get(API, params={"words": word}).json()["items"]
            assert (
                sum(
                    "orange" in p["transcript"] and "yellow" in p["transcript"]
                    for item in items
                    for p in item["parts"]
                )
                == 1
            )


def test_encrypted_audio_never_reaches_a_model(automatic, monkeypatch):
    path, _, args = automatic
    sent = []
    decode, request = listen_automatic.decode_batch, listen_transcribe._request
    monkeypatch.setattr(
        listen_automatic,
        "decode_batch",
        lambda python, folder, samples: (
            sent.extend(int(a[0]) for a in samples) or decode(python, folder, samples)
        ),
    )
    monkeypatch.setattr(
        listen_transcribe,
        "_request",
        lambda endpoint, model, mp3: sent.append(mp3[0]) or request(endpoint, model, mp3),
    )
    with closing(sqlite3.connect(path)) as db, db:
        # The writer drops this audio. Put it back, on a type that both models read.
        db.execute(
            "update calls set mp3=?,protocol='airband-am' where encrypted=1",
            (str(path.parent / "3.mp3"),),
        )
    assert cli.main(args) == 0
    assert set(sent) == {0, 1, 2}


def test_transcripts_leave_calls_alone(postgres, automatic):
    pg, _ = postgres
    path, file, args = automatic
    events = (
        "select e.*,c.* from radio.event e left join radio.call c on c.event_id=e.id order by e.id"
    )
    readings = """select c.freq_hz-120000000,t.model,t.version,t.state,t.text,t.reason
        from radio.call_transcript t join radio.event c on c.id=t.event_id order by 1,2"""
    listen_search.initialise(pg)
    listen_search.sync(pg, path)
    before = pg.execute(events).fetchall()
    assert pg.execute(readings).fetchall() == []  # no model is set up yet
    assert cli.main(args) == 0
    assert listen_search.sync(pg, path)[1:] == [0, 0]
    assert pg.execute(events).fetchall() == before
    general, special = ("cohere-transcribe-2", "general-v1"), ("specialist", "special-v1")
    assert pg.execute(readings).fetchall() == [
        (0, *general, "done", "orange", None),
        (0, *special, "done", "yellow", None),
        (1, *general, "done", "orange orange", None),
        (2, *general, "no speech", None, None),
        (2, *special, "done", "yellow", None),
        (3, *general, "not allowed", None, "encrypted"),
    ]
    settings = pg.execute("select model,settings from radio.transcript order by model").fetchall()
    assert {name for _, item in settings for name in item} == {"batch_size", "protocols", "digest"}
    assert "weights" not in str(settings) and "127.0.0.1" not in str(settings)
    file.write_text(file.read_text().replace("general-v1", "general-v2"))
    assert cli.main([*args, "--call", "1"]) == 0
    listen_search.sync(pg, path)
    found = pg.execute(readings).fetchall()
    assert found[:3] == [
        (0, "cohere-transcribe-2", "general-v2", "done", "orange", None),
        (0, *special, "done", "yellow", None),
        (1, *general, "done", "orange orange", None),
    ]
    # This store is the whole truth about its calls, so a call that leaves takes its text with it.
    with closing(listen_store._open(path)) as db, db:
        db.execute("delete from calls where id=1")
    listen_search.sync(pg, path)
    assert pg.execute(readings).fetchall() == found[2:]
    assert pg.execute("select count(*) from radio.transcript").fetchone() == (3,)
    assert pg.execute("select count(*) from radio.document").fetchone() == (2,)


def test_watcher_waits_its_turn_then_releases_card(automatic, monkeypatch):
    import fcntl
    import threading

    path, file, args = automatic

    class EndPass(Exception):
        pass

    def finish(_):
        raise EndPass

    monkeypatch.setattr(listen_transcribe.time, "sleep", finish)
    with (file.parent / "card").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        timer = threading.Timer(0.25, fcntl.flock, args=(owner, fcntl.LOCK_UN))
        timer.start()
        try:
            with pytest.raises(EndPass):
                cli.main([*args, "--watch"])
        finally:
            timer.join()
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select count(*) from automatic_transcripts").fetchone() == (5,)

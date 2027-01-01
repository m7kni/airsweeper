"""Drive the command with invented tones, a disposable replica and a model process stand-in."""

import asyncio
import json
import os
import select
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from airsweeper import listen_conversations, listen_search, listen_store
from airsweeper.listen import transcript_queue
from airsweeper.synth.base import fm
from airsweeper.viewer import migrate, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.refresh import coverage, search_items
from tests.viewer.data import AUDIO, Recording, calls

pytest_plugins = ["tests.test_listen_search"]


def _audio(path: Path) -> None:
    seconds, pitch = 0.5, 400
    rate = 16000
    tone = fm(np.full(round(rate * seconds), pitch, dtype=float), rate).real
    pcm = (tone * 8000).astype("<i2")
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            str(path),
        ],
        input=pcm.tobytes(),
        check=True,
        timeout=10,
    )


def _reader(tmp_path: Path):
    program = tmp_path / "model"
    program.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, select, sys
from pathlib import Path
marker=Path(sys.argv[-1]) / 'invocations'
report=marker.with_name('selection')
if report.exists():
    report.write_text(json.dumps([os.getenv('CUDA_VISIBLE_DEVICES'), 'OTHER_SETTING' in os.environ]))
if marker.with_name('absent').exists():
    print('{"failure":"card"}',flush=True)
    sys.exit(1)
print('{"ready":true}',flush=True)
while header:=sys.stdin.buffer.read(4):
    size=int.from_bytes(header,'little')
    assert size>0 and len(sys.stdin.buffer.read(size))==size
    with marker.open('a') as stream:
        print(sys.argv[-2],file=stream)
    if '--nvidia' in sys.argv and marker.with_name('claimed').exists():
        marker.with_name('claimed').write_bytes(b'1')
        with marker.with_name('resume').open('rb') as resume:
            assert select.select([resume], [], [], 65)[0] and resume.read(1) == b'1'
    if marker.with_name('full').exists():
        print('{"failure":"memory"}',flush=True)
        sys.exit(1)
    if marker.with_name('hang').exists():
        sys.stdin.buffer.read(1)
    text='example gate' if sys.argv[-2]=='atc-whisper' else 'example dock'
    print(json.dumps({'text':text,'gpu_mib':12,'segments':[
      {'text':text,'start':0,'end':0.1,'confidence':0.8}]}),flush=True)
"""
    )
    program.chmod(0o700)
    return program


def _command(postgres, tmp_path, *modes):
    pg, dsn = postgres
    rec = Recording("invented", "EX-a", calls.SIX, calls.CHANNEL)
    for i, mode in enumerate(modes, 1):
        rec.add("calls", mode, i, seconds=0.5, status="audio", file=f"{i}.mp3")
        _audio(tmp_path / f"{i}.mp3")
    path = tmp_path / "source.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, AUDIO, rec.rows, rec.source)
    listen_search.initialise(pg)
    listen_search.sync(pg, path)
    return [
        sys.executable,
        "-m",
        "airsweeper.listen.openvino_job",
        "--dsn-file",
        str(dsn),
        "--root",
        f"{AUDIO}={tmp_path}",
        "--python",
        str(_reader(tmp_path)),
        "--models",
        str(tmp_path),
    ]


def _run(command, *args):
    result = subprocess.run(
        command + list(args), check=False, capture_output=True, timeout=50, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "example dock" not in result.stdout + result.stderr
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("backend", ["openvino", "nvidia"])
def test_worker_recovers_from_queue_lock(postgres, tmp_path, backend):
    pg, _ = postgres
    command = [*_command(postgres, tmp_path, "marine-fm"), "--backend", backend]
    worker = None
    try:
        with pg.transaction():
            if backend == "openvino":
                # Block model registration before the worker sees the queue.
                pg.execute("LOCK radio.transcript_model IN ACCESS EXCLUSIVE MODE")
            else:
                # Allow selection and inference but block the answer's insert.
                pg.execute("LOCK radio.transcript IN SHARE MODE")
            worker = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            assert worker.stderr and select.select([worker.stderr], [], [], 20)[0]
            notice = worker.stderr.readline()
            assert "retry" in notice.lower(), notice
            assert "example dock" not in notice and str(tmp_path) not in notice
        output, errors = worker.communicate(timeout=20)
        assert worker.returncode == 0, errors
        assert json.loads(output.splitlines()[-1]) == {"done": 1, "waiting": 0, "failed": 0}
    finally:
        if worker and worker.poll() is None:
            worker.kill()
            worker.wait(timeout=10)
    assert (tmp_path / "invocations").read_text().splitlines() == ["cohere-transcribe-2"]
    assert pg.execute("SELECT source,text,attempts FROM radio.transcript").fetchall() == [
        (backend, "example dock", 1)
    ]


def test_blocked_save_yields_to_newer_answer(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "marine-fm")
    [job] = transcript_queue.pending(pg, "cohere-transcribe-2", 1)
    worker = None
    try:
        with pg.transaction():
            pg.execute("LOCK radio.transcript IN SHARE MODE")
            worker = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert worker.stderr and select.select([worker.stderr], [], [], 20)[0]
            assert b"retry" in worker.stderr.readline()
            # A loader can publish an answer while the worker holds its session claim.
            pg.execute("SET LOCAL lock_timeout='2s'")
            assert transcript_queue.save(pg, job, "new", "other answer", [], None, backend="nvidia")
        _, errors = worker.communicate(timeout=20)
        assert worker.returncode == 0, errors
    finally:
        if worker and worker.poll() is None:
            worker.kill()
            worker.wait(timeout=10)
    # The losing worker made no progress, so its last poll predates the loader's commit.
    assert _run(command, "--status") == {"done": 1, "waiting": 0, "failed": 0}
    assert pg.execute("SELECT source,text,attempts FROM radio.transcript").fetchall() == [
        ("nvidia", "other answer", 1)
    ]


def test_model_device_selection(postgres, tmp_path, monkeypatch):
    command = _command(postgres, tmp_path, "marine-fm")
    report = tmp_path / "selection"
    report.touch()
    monkeypatch.setenv("OTHER_SETTING", "invented")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2")
    _run(command, "--backend", "nvidia")
    assert json.loads(report.read_text()) == ["2", False], (
        "NVIDIA selector lost or environment leaked"
    )
    _run(command, "--check", "1")
    assert json.loads(report.read_text()) == [None, False]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    _run(command, "--backend", "nvidia", "--check", "1")
    assert json.loads(report.read_text()) == ["", False]
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES")
    _run(command, "--backend", "nvidia", "--check", "1")
    assert json.loads(report.read_text()) == [None, False]


def test_job_writes_model_readings_and_check_is_read_only(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "marine-fm", "military-am")
    assert _run(command, "--status") == {"waiting": 2, "done": 0, "failed": 0}
    assert not (tmp_path / "invocations").exists()
    assert _run(command) == {"waiting": 0, "done": 2, "failed": 0}
    assert _run(command)["waiting"] == 0
    assert (tmp_path / "invocations").read_text().splitlines() == [
        "cohere-transcribe-2",
        "atc-whisper",
    ]
    rows = pg.execute("SELECT model,text FROM radio.transcript ORDER BY priority").fetchall()
    assert rows == [("atc-whisper", "example gate"), ("cohere-transcribe-2", "example dock")]
    pg.execute("UPDATE radio.transcript SET text='other gate' WHERE model='atc-whisper'")
    before = pg.execute("SELECT * FROM radio.transcript ORDER BY model").fetchall()
    check = _run(command, "--check", "2")
    assert check["atc-whisper"] == {"compared": 1, "words": 2, "edits": 1, "identical": 0}
    assert check["cohere-transcribe-2"]["identical"] == 1
    assert pg.execute("SELECT * FROM radio.transcript ORDER BY model").fetchall() == before


def _historical(pg, count):
    ids = [event for (event,) in pg.execute("SELECT id FROM event ORDER BY t LIMIT %s", (count,))]
    pg.execute(
        """UPDATE call SET historical_reason='accepted_without_observations',
            observed_encrypted=NULL,observed_available=NULL WHERE event_id=ANY(%s)""",
        (ids,),
    )
    pg.execute(
        """UPDATE event SET fields=fields || '{"encrypted":false}' WHERE id=ANY(%s)""", (ids,)
    )
    pg.execute("INSERT INTO regroup SELECT id FROM recording ON CONFLICT DO NOTHING")
    listen_conversations.rebuild(pg, replica=True)
    return ids


def test_historical_speech_follows_fresh_and_updates_coverage(postgres, tmp_path):
    pg, dsn = postgres
    command = _command(postgres, tmp_path, "airband-am", "dmr", "dmr", "airband-am", "dmr")
    air, general, encrypted = _historical(pg, 3)
    # Analogue readers do not carry a digital encryption verdict.
    pg.execute("""UPDATE event SET fields=fields || '{"encrypted":null}' WHERE id=%s""", (air,))
    pg.execute(
        """UPDATE event SET encrypted=true,fields=fields || '{"encrypted":true}' WHERE id=%s""",
        (encrypted,),
    )
    pg.execute("UPDATE call SET restricted=true,mp3=NULL WHERE event_id=%s", (encrypted,))
    assert (
        pg.execute(
            "SELECT FROM conversation_members WHERE call=ANY(%s)", ([air, general],)
        ).fetchall()
        == []
    )
    with pg.transaction():
        for group in migrate.SCHEMAS:
            migrate.apply(pg, group)
    transcript_queue.register(pg, "example")

    def states(state, calls, excluded):
        assert pg.execute(
            "SELECT event_id,model,state FROM call_transcript ORDER BY event_id"
        ).fetchall() == sorted([(event, model, state) for event, model in calls] + [excluded])

    def counts():
        return pg.execute("""SELECT model,possible,ready,waiting FROM viewer_derived.coverage_field
            WHERE field='Speech' ORDER BY model""").fetchall()

    async def project(*, after_reading=False):
        address = dsn.read_text()
        db = Database(address, address)
        await db.open()
        try:
            if after_reading:
                await search_items.transcripts(db)
                await coverage._compare(db)
            assert await refresh.refresh(db, 15)
        finally:
            await db.close()

    fresh_air, fresh_general = [
        event
        for (event,) in pg.execute(
            "SELECT id FROM event WHERE id<>ALL(%s) ORDER BY t", ([air, general, encrypted],)
        )
    ]
    expected = []
    for old, new, model in (
        (air, fresh_air, "atc-whisper"),
        (general, fresh_general, "cohere-transcribe-2"),
    ):
        jobs = transcript_queue.pending(pg, model, 5)
        assert len(jobs) == 2, "clear historical calls were skipped by the speech queue"
        assert [job.event for job in jobs] == [new, old]
        expected.extend([(old, model), (new, model)])
    excluded = (encrypted, "cohere-transcribe-2", "not allowed")
    states("waiting", expected, excluded)
    asyncio.run(project())
    assert counts() == [("atc-whisper", 2, 0, 2), ("cohere-transcribe-2", 2, 0, 2)]
    assert _run(command) == {"waiting": 0, "done": 4, "failed": 0}
    assert (tmp_path / "invocations").read_text().splitlines() == [
        "cohere-transcribe-2",
        "atc-whisper",
        "cohere-transcribe-2",
        "atc-whisper",
    ]
    states("done", expected, excluded)
    assert pg.execute("SELECT count(*) FROM transcript").fetchone() == (4,)
    asyncio.run(project(after_reading=True))
    assert counts() == [("atc-whisper", 2, 2, 0), ("cohere-transcribe-2", 2, 2, 0)]


def test_historical_speech_refuses_uncertain_restricted_and_protected_audio(postgres, tmp_path):
    pg, _ = postgres
    _command(postgres, tmp_path, "dmr", "dmr", "dmr", "dmr", "dmr")
    clear, restricted, uncertain, protected, contradictory = _historical(pg, 5)
    # Deliberately retain invented audio even on inconsistent rows, so no missing-file check
    # can stand in for a refusal by the queue.
    pg.execute("UPDATE call SET restricted=true WHERE event_id=%s", (restricted,))
    pg.execute(
        """UPDATE event SET fields=fields || '{"encrypted":null}' WHERE id=%s""", (uncertain,)
    )
    pg.execute(
        """UPDATE event SET fields=fields || '{"decoded":{"protected":true}}' WHERE id=%s""",
        (protected,),
    )
    pg.execute(
        """UPDATE event SET fields=fields || '{"encrypted":true}' WHERE id=%s""", (contradictory,)
    )
    [job] = transcript_queue.pending(pg, "cohere-transcribe-2", 10)
    assert job.event == clear
    pg.execute("UPDATE call SET restricted=true WHERE event_id=%s", (clear,))
    with transcript_queue.claim(pg, job, 5) as claimed:
        assert not claimed
    assert not transcript_queue.save(pg, job, "example", "lantern", [], None)
    assert transcript_queue.count(pg) == (0, 0, 0)
    assert pg.execute("SELECT count(*) FROM transcript").fetchone() == (0,)


def test_nvidia_check_reports_safe_failure_counts(postgres, tmp_path):
    command = [*_command(postgres, tmp_path, "marine-fm", "nfm"), "--backend", "nvidia"]
    assert _run(command)["done"] == 2
    (tmp_path / "1.mp3").write_bytes(b"invented broken audio")
    (tmp_path / "2.mp3").unlink()
    result = subprocess.run(
        [*command, "--check", "2"], capture_output=True, text=True, timeout=50, check=False
    )
    assert result.returncode == 1
    assert result.stderr.strip() == "Transcription stopped: RuntimeError"
    totals, summary = map(json.loads, result.stdout.splitlines())
    assert totals == {"done": 2, "waiting": 0, "failed": 0}
    assert summary == {
        "cohere-transcribe-2": {"failures": 2, "invalid_audio": 1, "missing_audio": 1}
    }, "comparison omitted safe failure counts"


def test_mixed_workers_claim_distinct_calls_and_keep_provenance(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "marine-fm", "nfm", "military-am")
    nvidia = [*command, "--backend", "nvidia"]
    for name in ("claimed", "resume"):
        os.mkfifo(tmp_path / name)
    with (
        (tmp_path / "claimed").open("r+b", buffering=0) as claimed,
        (tmp_path / "resume").open("r+b", buffering=0) as resume,
        subprocess.Popen(nvidia, stdout=subprocess.PIPE) as worker,
    ):
        try:
            assert select.select([claimed], [], [], 20)[0]
            assert claimed.read(1) == b"1"
            assert _run(command) == {"done": 2, "waiting": 1, "failed": 0}
            resume.write(b"1")
            assert worker.wait(timeout=20) == 0
        finally:
            if worker.poll() is None:
                resume.write(b"1")
                worker.kill()
                worker.wait(timeout=10)
    before = pg.execute("SELECT * FROM radio.transcript_model ORDER BY model").fetchall()
    assert _run(nvidia)["done"] == _run(command)["done"] == 3
    assert pg.execute("SELECT * FROM radio.transcript_model ORDER BY model").fetchall() == before
    assert pg.execute(
        "SELECT model,source,version FROM radio.transcript ORDER BY model,source"
    ).fetchall() == [
        ("atc-whisper", "openvino", "openvino-int8-1"),
        ("cohere-transcribe-2", "nvidia", "cohere-bf16-1"),
        ("cohere-transcribe-2", "openvino", "openvino-int8-1"),
    ]
    assert (tmp_path / "invocations").read_text().splitlines() == [
        "cohere-transcribe-2",
        "cohere-transcribe-2",
        "atc-whisper",
    ]


def test_nvidia_profile_leaves_airband_for_intel(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "airband-am", "marine-fm")
    config = tmp_path / "profile.toml"
    config.write_text(f"""[speech]
backend='nvidia'
model='cohere-transcribe-2-nano'
dsn_file='{command[4]}'
root=['{command[6]}']
python='{command[8]}'
models='{command[10]}'
""")
    args = [sys.executable, "-m", "airsweeper", "listen", "transcribe", "--config", str(config)]
    assert _run(args) == {"done": 1, "waiting": 1, "failed": 0}
    assert _run(command, "--model", "cohere-transcribe-2-nano")["done"] == 2
    assert (tmp_path / "invocations").read_text().splitlines() == [
        "cohere-transcribe-2-nano",
        "atc-whisper",
    ]
    pg.execute("SELECT pg_advisory_lock(119323303)")
    refused = subprocess.run(command, timeout=15, capture_output=True, check=False)
    assert refused.returncode != 0 and b"older transcription worker" in refused.stderr


def test_openvino_profile(postgres, tmp_path):
    command = _command(postgres, tmp_path, "marine-fm", "airband-am")
    config = tmp_path / "profile.toml"
    config.write_text(f"""[speech]
backend='openvino'
dsn_file='{command[4]}'
root=['{command[6]}']
python='{command[8]}'
models='{command[10]}'
""")
    assert _run(
        [sys.executable, "-m", "airsweeper", "listen", "transcribe", "--config", str(config)]
    ) == {"waiting": 0, "done": 2, "failed": 0}
    assert (tmp_path / "invocations").read_text().splitlines() == [
        "cohere-transcribe-2",
        "atc-whisper",
    ]


def test_nano_profile_keeps_both_models(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "marine-fm")
    assert _run(command)["done"] == 1
    config = tmp_path / "nano.toml"
    config.write_text(f"""[speech]
backend='openvino'
model='cohere-transcribe-2-nano'
dsn_file='{command[4]}'
root=['{command[6]}']
python='{command[8]}'
models='{command[10]}'
""")
    args = [sys.executable, "-m", "airsweeper", "listen", "transcribe", "--config", str(config)]
    for _ in range(2):
        assert _run(args)["done"] == 1
    assert (tmp_path / "invocations").read_text().splitlines() == [
        "cohere-transcribe-2",
        "cohere-transcribe-2-nano",
    ]
    assert pg.execute("SELECT model FROM radio.transcript ORDER BY model").fetchall() == [
        ("cohere-transcribe-2",),
        ("cohere-transcribe-2-nano",),
    ]


def test_timeout_stops_reader_and_exhaustion_survives_restart(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "nfm")
    (tmp_path / "hang").touch()
    assert _run(command, "--timeout", "1") == {"done": 0, "failed": 1, "waiting": 0}
    assert _run(command)["failed"] == 1
    assert pg.execute("SELECT state,attempts,failure,text FROM radio.transcript").fetchall() == [
        ("failed", 3, "timeout", None)
    ]
    assert len((tmp_path / "invocations").read_text().splitlines()) == 3


def test_replica_watcher_delays_timeout(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "nfm")
    (tmp_path / "hang").touch()
    with subprocess.Popen(
        [*command, "--watch", "1", "--timeout", "1"], stdout=subprocess.PIPE
    ) as watcher:
        try:
            # Initial count, after the first failure, then after the next poll.
            for _ in range(3):
                assert watcher.stdout and select.select([watcher.stdout], [], [], 15)[0]
                assert json.loads(watcher.stdout.readline())["waiting"] == 1
            assert pg.execute("SELECT failure,attempts FROM radio.transcript").fetchall() == [
                ("timeout", 1)
            ]
        finally:
            watcher.terminate()
            watcher.wait(timeout=10)


def test_card_errors_leave_attempts_for_another_worker(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "nfm")
    for fault, diagnostic in (("absent", "NVIDIA card"), ("full", "card memory")):
        marker = tmp_path / fault
        marker.touch()
        failed = subprocess.run(
            [*command, "--backend", "nvidia"],
            capture_output=True,
            timeout=20,
            check=False,
            text=True,
        )
        assert failed.returncode != 0 and diagnostic in failed.stderr
        assert pg.execute("SELECT attempts FROM radio.transcript").fetchall() == []
        marker.unlink()
    assert _run(command)["done"] == 1
    assert pg.execute("SELECT attempts FROM radio.transcript").fetchall() == [(1,)]


def test_replica_rejects_bad_audio_once_and_continues(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "nfm", "marine-fm")
    (tmp_path / "1.mp3").write_bytes(b"invalid")
    assert _run(command) == {"done": 1, "failed": 1, "waiting": 0}
    assert pg.execute(
        "SELECT failure,attempts FROM radio.transcript WHERE state='failed'"
    ).fetchall() == [("invalid_audio", 1)]


def test_watcher_takes_new_audio_after_idle_and_shares_queue(postgres, tmp_path):
    pg, _ = postgres
    command = _command(postgres, tmp_path, "nfm")
    pg.execute("UPDATE radio.call SET mp3=NULL")
    with subprocess.Popen([*command, "--watch", "1"], stdout=subprocess.PIPE) as watcher:
        try:

            def counts():
                assert watcher.stdout and select.select([watcher.stdout], [], [], 15)[0]
                return json.loads(watcher.stdout.readline())

            assert counts()["waiting"] == 0
            second = subprocess.run(command, timeout=15, capture_output=True, check=False)
            assert second.returncode == 0, "second speech worker refused"
            pg.execute("UPDATE radio.call SET mp3=%s", (str(AUDIO / "1.mp3"),))
            for _ in range(10):
                if counts()["done"] == 1:
                    break
            assert pg.execute("SELECT text FROM radio.transcript").fetchall() == [("example dock",)]
        finally:
            watcher.terminate()
            watcher.wait(timeout=10)

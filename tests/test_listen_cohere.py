"""The speech adapter keeps rejected proposals private and releases the GPU between batches."""

import fcntl
import io
import json
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import cli, listen_store, listen_transcribe
from airsweeper.cohere_batch import budget
from airsweeper.listen_cohere import Cohere
from airsweeper.listen_parakeet import Parakeet


def test_agreement_is_necessary_but_not_sufficient(monkeypatch):
    monkeypatch.setattr(listen_transcribe, "_heard", lambda x: True)
    config = Cohere("python", "weights", "a", "second", "b", 0.7)
    audio = np.ones(24000)
    first = {"text": "Open gate", "start": 0.2, "end": 2.8, "confidence": 0.93}
    for change, repeat in [
        ({}, {"confidence": 0.6}),
        ({}, {"text": "Close gate"}),
        ({"text": "Thanks for watching"}, {}),
        ({"text": "Go"}, {}),
        ({"text": "go go go go go go"}, {}),
        ({"confidence": 0.0}, {}),
    ]:
        candidate = first | change
        result = config.decide(audio, candidate, candidate | repeat, candidate["text"])
        assert result == ("speech_not_understood", None, None, "[]", 0.0)
    assert (
        Cohere("python", "weights", "a", "second", "b").decide(audio, first, first, "Open gate")[1]
        is None
    )
    assert budget(1) < budget(4) < budget(20)
    assert budget(1) < 64 < budget(20)


def test_cohere_batch_restart_and_privacy(tmp_path, monkeypatch, capsys):
    database = tmp_path / "listen.db"
    config = tmp_path / "config.toml"
    lock = tmp_path / "gpu.lock"
    config.write_text(f"""[speech]
python = "python"
directory = "local"
parakeet = "cpu"
version = "a"
verifier_version = "b"
batch_size = 2
minimum = 0.7
[gpu]
lock = "{lock}"
""")
    rows = []
    for i in range(6):
        name = f"{i}.mp3"
        (tmp_path / name).write_bytes(bytes([i]))
        rows.append(
            (
                "calls",
                {
                    "mode": "test",
                    "mhz": 440,
                    "utc": f"2025-01-01T00:00:0{i}Z",
                    "file": name,
                    "status": "audio",
                    "encrypted": i == 5,
                },
            )
        )
    with listen_store.run(database, {}) as (db, run):
        listen_store.write(db, run, tmp_path, rows)
    monkeypatch.setattr(
        listen_transcribe, "_pcm", lambda data, rate=8000: np.full(rate * 3, data[0], float)
    )
    monkeypatch.setattr(listen_transcribe, "_heard", lambda x: bool(x.any()))
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: b"8000")
    calls = []

    def decode(self, samples):
        with lock.open() as stream, pytest.raises(BlockingIOError):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        calls.append(len(samples))
        return [
            {"text": "Open gate", "start": 0.2, "end": 2.8, "confidence": 0.85} for _ in samples
        ]

    def verify(self, x):
        with lock.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return SimpleNamespace(text="Closed gate" if x[0] == 2 else "Open gate.")

    monkeypatch.setattr(Cohere, "decode", decode)
    monkeypatch.setattr(Parakeet, "_decode", verify)
    args = ["listen", "transcribe", "--database", str(database), "--config", str(config)]
    with lock.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        assert cli.main(args) == 1
        assert not calls
    assert cli.main(args) == 0
    assert cli.main(args) == 0
    assert calls == [4, 4]
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("select call,status from call_transcripts order by call").fetchall() == [
            (1, "no_speech"),
            (2, "transcribed"),
            (3, "uncertain"),
            (4, "transcribed"),
            (5, "transcribed"),
        ]
        assert db.execute("select count(*) from transcript_document").fetchone() == (3,)
        segment = json.loads(
            db.execute(
                "select segments from call_transcripts where call=3 and text is null"
            ).fetchone()[0]
        )[0]
        assert segment == {
            "text": "Open gate",
            "verifier_text": "Closed gate",
            "start": 0.2,
            "end": 2.8,
            "confidence": 0.85,
        }
        config.write_text(config.read_text().replace("0.7", "0.9"))
        assert cli.main([*args, "--call", "2"]) == 0
        assert calls == [4, 4, 2]
        assert db.execute("select count(*) from transcript_document").fetchone() == (2,)
    stdout, stderr = capsys.readouterr()
    assert "gate" not in stdout + stderr


@pytest.fixture
def aligned_reader():
    class Batch(dict):
        def to(self, *args, **kwargs):
            return self

    class Logits:
        def float(self):
            return self

        def softmax(self, axis):
            return self

        def gather(self, axis, ids):
            return np.array([[0.85]])

    torch = SimpleNamespace(stack=lambda rows, dim: np.stack(rows, axis=dim))
    output = SimpleNamespace(
        sequences=np.array([[1, 2, 3]]),
        scores=[Logits(), Logits()],
        alignment_logits=SimpleNamespace(word_timestamp_logits=np.array([[[0, 1]]])),
    )
    model = SimpleNamespace(
        dtype="test",
        generation_config=SimpleNamespace(eos_token_id=3),
        generate=lambda **kwargs: output,
    )
    batch = Batch(attention_mask=np.ones((1, 8)), audio_chunk_index=[(0, None)])

    def align(texts, logits, mask, language):
        assert texts == ["orange"] and language == "en"
        assert logits is output.alignment_logits and mask is batch["attention_mask"]
        return [{"chunks": [{"text": "orange", "timestamp": (0.08, 0.48)}], "unaligned_words": []}]

    processor = SimpleNamespace(
        apply_transcription_request=lambda *args, **kw: batch,
        decode=lambda *args, **kw: ["orange"],
        align_word_timestamps=align,
        word_start_token="blank",
        alignment_tokenizer=SimpleNamespace(convert_tokens_to_ids=lambda token: 0),
    )
    return model, processor, torch


def test_native_word_alignment(aligned_reader):
    from airsweeper import cohere_batch

    model, processor, torch = aligned_reader
    [row] = cohere_batch.decode(model, processor, [np.zeros(16000)], torch, word_timestamps=True)
    assert row["complete"] and row["confidence"] == 0.85
    assert row["words"] == [{"text": "orange", "start": 0.08, "end": 0.48}]


def test_replica_nvidia_wire(aligned_reader, tmp_path, monkeypatch):
    from airsweeper.listen import openvino_speech as wire

    model, processor, torch = aligned_reader
    torch.cuda = SimpleNamespace(
        device_count=lambda: 0,
        is_bf16_supported=lambda **kw: True,
        OutOfMemoryError=MemoryError,
        memory_reserved=lambda: 2**23,
    )
    torch.set_num_threads = lambda _: None
    torch.inference_mode = nullcontext
    torch.bfloat16 = "bf16"
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "torchaudio", SimpleNamespace())
    name = "cohere-transcribe-2-nano"
    with pytest.raises(wire.DeviceFailure, match="card"):
        wire.Nvidia(name, tmp_path)
    torch.cuda.device_count = lambda: 1

    def weights(root, **options):
        assert root == tmp_path / "cohere-nano"
        assert options["local_files_only"] and options["device_map"] == "cuda"
        return SimpleNamespace(eval=lambda: model)

    transformers = SimpleNamespace(
        AutoProcessor=SimpleNamespace(from_pretrained=lambda *a, **kw: processor),
        AutoModelForSpeechSeq2Seq=SimpleNamespace(from_pretrained=weights),
    )
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    reader = wire.Nvidia(name, tmp_path, word_timestamps=True)
    data = np.zeros(16000, dtype="<f4").tobytes()
    replies = io.StringIO()
    wire.run(reader, io.BytesIO(len(data).to_bytes(4, "little") + data), replies)
    ready, response = map(json.loads, replies.getvalue().splitlines())
    assert ready == {"ready": True}
    assert response == {
        "text": "orange",
        "gpu_mib": 8,
        "segments": [{"text": "orange", "confidence": 0.85, "start": 0.08, "end": 0.48}],
    }

    def exhausted(**kwargs):
        raise MemoryError

    model.generate = exhausted
    with pytest.raises(wire.DeviceFailure, match="memory"):
        reader(np.zeros(16000))


def test_microbatch_limit(monkeypatch):
    from airsweeper import diagnostics

    def child(cmd, **kwargs):
        assert 1 <= int(cmd[-1]) <= 6
        return subprocess.CompletedProcess(cmd, 0, json.dumps([{}] * 64))

    monkeypatch.setattr(diagnostics, "run_program", child)
    Cohere("python", "local", "a", "cpu", "b").decode([np.zeros(16)] * 64)


def test_microbatch_tail():
    from airsweeper import cohere_batch

    class Processor:
        def apply_transcription_request(self, samples, **kwargs):
            assert np.array_equal(samples[0], np.r_[np.ones(17), np.zeros(463)])
            raise StopIteration

    with pytest.raises(StopIteration):
        cohere_batch.decode(None, Processor(), [np.ones(17)], None)


def test_offline_batch_interpreter_without_gpu(tmp_path, monkeypatch):
    # Exercise the real child protocol without any weights or speech.
    from airsweeper import listen_cohere

    monkeypatch.setattr(listen_cohere, "__file__", str(tmp_path / "listen_cohere.py"))
    program = tmp_path / "cohere_batch.py"
    program.write_text(
        "import json,sys\n"
        "lengths=json.loads(sys.stdin.buffer.readline())\n"
        "assert lengths==[8,16] and len(sys.stdin.buffer.read())==96\n"
        "print(json.dumps([{'text':''},{'text':''}]))\n"
    )
    config = Cohere(sys.executable, "local", "a", "cpu", "b")
    assert config.decode([np.zeros(8), np.zeros(16)]) == [{"text": ""}, {"text": ""}]
    program.write_text("raise SystemExit(75)\n")
    with pytest.raises(BlockingIOError):
        config.decode([np.zeros(16)])
    program.write_text("raise SystemExit(65)\n")
    with pytest.raises(ValueError):
        config.decode([np.zeros(16)])
    program.write_text("raise SystemExit(1)\n")
    with pytest.raises(subprocess.CalledProcessError):
        config.decode([np.zeros(16)])

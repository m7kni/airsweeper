"""Feed framed synthetic audio to the worker with stand-ins for the model libraries."""

import io
import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper.listen import openvino_speech as worker
from airsweeper.synth.base import fm


def _frame(seconds):
    tone = fm(np.full(round(seconds * 16000), 400.0), 16000).real
    data = tone.astype("<f4").tobytes()
    return len(data).to_bytes(4, "little") + data


def _run(model, data, tmp_path):
    replies = io.StringIO()
    worker.run(worker.load(model, tmp_path), io.BytesIO(data), replies, tmp_path)
    ready, *rows = map(json.loads, replies.getvalue().splitlines())
    assert ready == {"ready": True}
    return rows


@pytest.fixture
def core(monkeypatch):
    core = SimpleNamespace(available_devices=["CPU", "GPU"], get_property=lambda *_: "discrete")
    device = SimpleNamespace(Type=SimpleNamespace(DISCRETE="discrete"))
    ov = SimpleNamespace(Core=lambda: core, properties=SimpleNamespace(device=device))
    monkeypatch.setitem(sys.modules, "openvino", ov)
    return core


def test_only_one_discrete_device(core, tmp_path):
    for devices in (["CPU"], ["GPU.0", "GPU.1"], ["GPU"]):
        core.available_devices = devices
        if devices == ["GPU"]:
            core.get_property = lambda *_: "integrated"
        with pytest.raises(ValueError):
            worker.load("atc-whisper", tmp_path)


@pytest.mark.parametrize("discrete", ["GPU.0", "GPU.1"])
def test_whisper_on_mixed_devices(core, tmp_path, monkeypatch, discrete):
    core.available_devices = ["CPU", "GPU.0", "GPU.1"]
    types = {d: "discrete" if d == discrete else "integrated" for d in ("GPU.0", "GPU.1")}
    core.get_property = lambda device, key: types[device]

    def pipeline(path, device, **options):
        assert device == discrete
        return SimpleNamespace(generate=lambda *a, **kw: SimpleNamespace(texts=[], chunks=[]))

    monkeypatch.setitem(sys.modules, "openvino_genai", SimpleNamespace(WhisperPipeline=pipeline))
    assert _run("atc-whisper", _frame(1), tmp_path) == [
        {"text": "", "segments": [], "gpu_mib": None}
    ]


def test_whisper_zero_duration_keeps_words_without_inventing_times(core, tmp_path, monkeypatch):
    chunks = [
        SimpleNamespace(text="red", start_ts=0, end_ts=-1),
        SimpleNamespace(text="green", start_ts=0, end_ts=1),
        SimpleNamespace(text="blue", start_ts=1, end_ts=1),
    ]
    result = SimpleNamespace(texts=["red green blue"], chunks=chunks)
    model = SimpleNamespace(generate=lambda *a, **kw: result)
    genai = SimpleNamespace(WhisperPipeline=lambda *a, **kw: model)
    monkeypatch.setitem(sys.modules, "openvino_genai", genai)
    assert _run("atc-whisper", _frame(1), tmp_path) == [
        {
            "text": "red green blue",
            "segments": [{"text": "green", "start": 0, "end": 1, "confidence": None}],
            "gpu_mib": None,
        }
    ]


def test_whisper_timing_loops_and_duplicate_memory_handles(core, tmp_path, monkeypatch):
    for name, client, size in [("a", 1, "512 KiB"), ("b", 1, "512 KiB"), ("c", 2, "2 MiB")]:
        (tmp_path / name).write_text(
            f"drm-driver: i915\ndrm-client-id: {client}\ndrm-resident-local0: {size}\n"
            "drm-resident-system0: 8 MiB\n"
        )
    results = iter([("repeat now " * 30, 0, 10), ("backwards", 1, 0.5), ("go", 0.25, -1)])

    def generate(audio, *, language, task, return_timestamps):
        assert language == "<|en|>" and task == "transcribe" and return_timestamps
        text, start, end = next(results)
        chunk = SimpleNamespace(text=text, start_ts=start, end_ts=end)
        return SimpleNamespace(texts=[text], chunks=[chunk], scores=[1.0])

    genai = SimpleNamespace(WhisperPipeline=lambda *a, **kw: SimpleNamespace(generate=generate))
    monkeypatch.setitem(sys.modules, "openvino_genai", genai)
    data = _frame(10) + _frame(2) + _frame(2) + _frame(1)[:-4]
    failed = {"failure": "invalid_response"}
    assert _run("atc-whisper", data, tmp_path) == [
        {"failure": "rejected_text"},
        failed,
        {
            "text": "go",
            "segments": [{"text": "go", "start": 0.25, "end": 2, "confidence": None}],
            "gpu_mib": 2.5,
        },
        failed,
    ]


def test_cohere_rejects_whole_capped_call_and_recovers(core, tmp_path, monkeypatch):
    torch = SimpleNamespace(set_num_threads=lambda n: None, set_num_interop_threads=lambda n: None)
    monkeypatch.setitem(sys.modules, "torch", torch)
    batch = {
        "input_features": SimpleNamespace(numpy=lambda: np.zeros((1, 2, 1))),
        "attention_mask": SimpleNamespace(sum=lambda _: SimpleNamespace(numpy=lambda: [2])),
        "decoder_input_ids": np.array([[13764]]),
    }

    def process(samples, **kw):
        (audio,) = samples
        if len(audio) < 16000:
            assert len(audio) == 480 and np.all(audio[1:] == 0)
        return batch

    words = {13764: "", 0: "repeat " * 20, 1: "red", 2: "green"}
    processor = SimpleNamespace(
        apply_transcription_request=process,
        decode=lambda tokens, **kw: words[tokens[-1]],
    )
    auto = SimpleNamespace(from_pretrained=lambda *a, **kw: processor)
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(AutoProcessor=auto))
    pieces = iter([[1, 3], [1] * 450, [1, 3], [2, 3], [0, 3], [1, 3], [3], [3]])

    def infer(inputs, **kw):
        if "audio_features" in inputs:
            core.tokens = iter(next(pieces))
            cross = np.zeros((1, 1, 1, 1, 1))
            return {"encoder_lengths": [1], "cross_k": cross, "cross_v": cross}
        logits = np.zeros((1, 1, 4))
        logits[0, 0, next(core.tokens)] = np.log(3)
        return {"new_k": 0, "new_v": 0, "logits": logits}

    core.read_model = lambda _: SimpleNamespace(reshape=lambda shapes: None)
    core.compile_model = lambda *a: SimpleNamespace(create_infer_request=lambda: core)
    core.infer = infer
    # The host now sends up to 30 seconds and shares two seconds of context.
    data = _frame(31) * 2 + _frame(10) + _frame(30 + 1 / 16000) + _frame(1 / 16000)
    first, second, loop, silent_tail, tiny = _run("cohere-transcribe-2", data, tmp_path)
    assert tiny == {"text": "", "segments": [], "gpu_mib": None}
    assert first == loop == {"failure": "rejected_text"}
    assert silent_tail == {
        "text": "red",
        "segments": [{"text": "red", "start": 0, "end": 30, "confidence": pytest.approx(0.5)}],
        "gpu_mib": None,
    }
    assert second == {
        "text": "red green",
        "segments": [
            {"text": "red", "start": 0, "end": 30, "confidence": pytest.approx(0.5)},
            {"text": "green", "start": 28, "end": 31, "confidence": pytest.approx(0.5)},
        ],
        "gpu_mib": None,
    }

    # An operator-supplied Nano graph can have different cache dimensions.
    def reshape(shapes):
        assert shapes["past_k"] == [2, 1, 1, 448, 64]

    dims = [SimpleNamespace(get_length=lambda n=n: n) for n in (2, 1, 1, 448, 64)]

    def graph(path):
        assert path.parent.name == "cohere-nano"
        return SimpleNamespace(
            input=lambda name: SimpleNamespace(partial_shape=dims),
            reshape=reshape,
            output=lambda name: None,
        )

    core.read_model = graph
    pieces = iter([[1, 3]])

    def nano(inputs, **kwargs):
        result = infer(inputs, **kwargs)
        if "audio_features" in inputs:
            result["word_timestamp_logits"] = np.array([[[1.0]]])
        return result

    core.infer = nano
    torch.from_numpy = lambda x: x
    monkeypatch.setitem(sys.modules, "torchaudio", SimpleNamespace())

    def align(text, alignment, mask, language):
        assert text == "red" and language == "en"
        assert alignment.word_timestamp_logits.tolist() == [[[1.0]]]
        return {"chunks": [{"text": "red", "timestamp": (0.25, 0.58)}], "unaligned_words": []}

    processor.align_word_timestamps = align
    model = worker.load("cohere-transcribe-2-nano", tmp_path, word_timestamps=True)
    assert model(np.zeros(16000)) == (
        "red",
        [{"text": "red", "start": 0.25, "end": 0.58, "confidence": pytest.approx(0.5)}],
    )


def test_nvidia_rejection_is_distinct_from_bad_model_output(tmp_path, monkeypatch):
    torch = SimpleNamespace(
        set_num_threads=lambda _: None,
        bfloat16="bf16",
        inference_mode=nullcontext,
        cuda=SimpleNamespace(
            device_count=lambda: 1,
            is_bf16_supported=lambda **_: True,
            memory_reserved=lambda: 0,
            OutOfMemoryError=MemoryError,
        ),
    )
    valid = {"text": "paper windmill", "complete": True, "start": 0, "end": 1, "confidence": 1}
    rows = iter(
        [{**valid, "text": "repeat " * 20}, {**valid, "complete": False}, {"text": []}, valid]
    )
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(
        worker.runpy, "run_path", lambda _: {"decode": lambda *a, **k: [next(rows)]}
    )
    transformers = SimpleNamespace(
        AutoProcessor=SimpleNamespace(from_pretrained=lambda *a, **k: None),
        AutoModelForSpeechSeq2Seq=SimpleNamespace(
            from_pretrained=lambda *a, **k: SimpleNamespace(eval=lambda: None)
        ),
    )
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    replies = io.StringIO()
    worker.run(worker.Nvidia("cohere-transcribe-2", tmp_path), io.BytesIO(_frame(1) * 4), replies)
    assert list(map(json.loads, replies.getvalue().splitlines())) == [
        {"ready": True},
        {"failure": "rejected_text"},
        {"failure": "rejected_text"},
        {"failure": "invalid_response"},
        {
            "text": valid["text"],
            "segments": [{key: valid[key] for key in ("text", "start", "end", "confidence")}],
            "gpu_mib": 0,
        },
    ]

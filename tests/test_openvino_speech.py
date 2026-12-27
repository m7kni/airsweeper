"""Feed framed synthetic audio to the worker with stand-ins for the model libraries."""

import io
import json
import sys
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
        failed,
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
    processor = SimpleNamespace(
        apply_transcription_request=lambda *a, **kw: batch,
        decode=lambda tokens, **kw: "red" if tokens[-1] == 1 else "green",
    )
    auto = SimpleNamespace(from_pretrained=lambda *a, **kw: processor)
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(AutoProcessor=auto))
    pieces = iter([[1, 3], [1] * 450, [1, 3], [2, 3]])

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
    first, second = _run("cohere-transcribe-2", _frame(29) * 2, tmp_path)
    assert first == {"failure": "invalid_response"}
    assert second == {
        "text": "red green",
        "segments": [
            {"text": "red", "start": 0, "end": 28, "confidence": pytest.approx(0.5)},
            {"text": "green", "start": 28, "end": 29, "confidence": pytest.approx(0.5)},
        ],
        "gpu_mib": None,
    }

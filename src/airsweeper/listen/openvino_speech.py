# /// script
# requires-python = "==3.12.*"
# dependencies = [
#   "numpy==2.5.5", "openvino==2026.5.1", "openvino-genai==2026.5.1.0",
#   "transformers==5.27.1",
#   "torch @ https://download-r2.pytorch.org/whl/cpu/torch-2.16.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl#sha256=3fbb45061f100b1ecc181ae0f4cae84f485569b51b59d069dff1127e2afb199e",
# ]
# ///
"""One offline speech model per process. The default OpenVINO reader uses CPU Torch."""

import importlib
import json
import math
import os
import re
import runpy
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import numpy as np

RATE = 16000
INVALID = (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, RuntimeError)


def _gpu_mib(directory):
    """Count each i915 client's resident local memory once across duplicate handles."""
    clients = set()
    total = None
    for fd in directory.glob("*"):
        try:
            info = dict(line.split(":", 1) for line in fd.read_text().splitlines() if ":" in line)
        except OSError:
            continue
        key = (info.get("drm-pdev"), info.get("drm-client-id", fd.name))
        if info.get("drm-driver", "").strip() != "i915" or key in clients:
            continue
        clients.add(key)
        for name, value in info.items():
            if not re.fullmatch(r"drm-resident-local\d*", name):
                continue
            if amount := re.fullmatch(r"\s*(\d+)\s*([KMG]iB|B)?\s*", value):
                scale = {"KiB": 1024, "MiB": 2**20, "GiB": 2**30}.get(amount[2], 1)
                total = (total or 0) + int(amount[1]) * scale
    return total / 2**20 if total is not None else None


class RejectedText(Exception):
    """A finished inference gave text the model's output rules cannot use."""


def _checked(text, seconds):
    # Allow fast speech and repeated instructions. Reject runaway decoder loops.
    words = re.findall(r"\w+", text.casefold())
    triples = Counter(zip(words, words[1:], words[2:], strict=False))
    if len(words) > 8 + 12 * seconds or max(triples.values(), default=0) >= max(8, len(words) / 5):
        raise RejectedText
    return text.strip()


class Cohere:
    """Greedy decoding for two-graph Cohere exports with stacked key/value caches."""

    def __init__(self, root, core, device, options, *, nano=False, word_timestamps=False):
        self.word_timestamps = word_timestamps
        torch = importlib.import_module("torch")
        torch.set_num_threads(1)
        torch.set_num_interop_threads(1)
        processor = importlib.import_module("transformers").AutoProcessor
        self.processor = processor.from_pretrained(root, local_files_only=True)
        encoder = core.read_model(root / "openvino_encoder_model.xml")
        if word_timestamps:
            # An old text-only export cannot supply alignment. Fail at load,
            # rather than guessing word times or consuming the queue's retries.
            encoder.output("word_timestamp_logits")
            importlib.import_module("torchaudio")
        self.encoder = core.compile_model(encoder, device, options).create_infer_request()
        decoder = core.read_model(root / "openvino_decoder_model.xml")
        self.shapes = {
            "input_ids": [1, 1],
            "cache_position": [1],
            "past_k": [8, 1, 4, 448, 128],
            "past_v": [8, 1, 4, 448, 128],
            "cross_k": [8, 1, 8, 448, 128],
            "cross_v": [8, 1, 8, 448, 128],
            "self_attn_mask": [1, 1, 1, 448],
            "cross_attn_mask": [1, 1, 1, 448],
        }
        if nano:
            # The smaller export need not share the full model's layer/head counts.
            for key in ("past_k", "past_v", "cross_k", "cross_v"):
                dims = decoder.input(key).partial_shape
                for axis in (0, 2, 4):
                    self.shapes[key][axis] = dims[axis].get_length()
        decoder.reshape(self.shapes)
        self.decoder = core.compile_model(decoder, device, options).create_infer_request()

    def _piece(self, audio):
        budget = 8 + math.ceil(len(audio) * 12 / RATE)
        # Even a tiny last fragment needs the feature extractor's reflection window.
        if len(audio) < 480:
            audio = np.pad(audio, (0, 480 - len(audio)))
        batch = self.processor.apply_transcription_request(
            [audio], language="en", transcript_mode="verbatim"
        )
        features = batch["input_features"].numpy()
        frames = features.shape[1]
        size = min(n for n in (608, 1216, 2432, 3520) if n >= frames)
        enc = self.encoder.infer(
            {
                "audio_features": np.pad(features, ((0, 0), (0, size - frames), (0, 0))),
                "audio_lengths": batch["attention_mask"].sum(-1).numpy(),
            },
            share_outputs=True,
        )
        valid = int(enc["encoder_lengths"][0])
        if not 1 <= valid <= 448:
            raise ValueError
        inputs = {
            key: np.zeros(shape, np.int64 if key in ("input_ids", "cache_position") else np.float32)
            for key, shape in self.shapes.items()
        }
        inputs["self_attn_mask"].fill(-1e4)
        inputs["cross_attn_mask"][..., valid:] = -1e4
        for key in ("cross_k", "cross_v"):
            inputs[key][:, :, :, :valid] = enc[key][:, :, :, :valid]
        tokens = batch["decoder_input_ids"][0].tolist()
        first = getattr(self.processor, "decoder_start_token_id", 13764)
        eos = getattr(getattr(self.processor, "tokenizer", None), "eos_token_id", 3)
        if tokens[0] != first:
            tokens.insert(0, first)
        prompt = len(tokens)
        score = 1.0
        for pos in range(prompt - 1 + budget):
            inputs["input_ids"][0, 0] = tokens[pos]
            inputs["cache_position"][0] = pos
            inputs["self_attn_mask"][..., pos] = 0
            output = self.decoder.infer(inputs, share_inputs=True, share_outputs=True)
            for suffix in ("k", "v"):
                inputs["past_" + suffix][:, :, :, pos : pos + 1] = output["new_" + suffix]
            if pos + 1 < prompt:
                continue
            logits = output["logits"][0, -1].astype(np.float32)
            if not np.isfinite(logits).all():
                raise ValueError
            token = int(logits.argmax())
            if token == eos:
                text = self.processor.decode(tokens, skip_special_tokens=True)
                words = None
                if text.strip() and self.word_timestamps:
                    torch = importlib.import_module("torch")
                    alignment = SimpleNamespace(
                        word_timestamp_logits=torch.from_numpy(enc["word_timestamp_logits"]),
                        word_boundary_logits=None,
                    )
                    times = self.processor.align_word_timestamps(
                        text, alignment, batch["attention_mask"], language="en"
                    )
                    if times["unaligned_words"] or not times["chunks"]:
                        raise ValueError("incomplete word alignment")
                    words = times["chunks"]
                return text, score, words
            tokens.append(token)
            score = min(score, 1 / float(np.exp(logits - logits[token]).sum()))
        raise RejectedText  # Reached the budget without an end token.

    def __call__(self, audio):
        # The parent plans windows before sending PCM. A direct wire user
        # can still send a whole call without pause hints.
        if len(audio) > 30 * RATE:
            planner = importlib.import_module(
                "airsweeper.listen.speech_windows" if __package__ else "speech_windows"
            )
            bounds = planner.windows(len(audio), ())
            return planner.joined(bounds, (self(audio[a:b]) for a, b in bounds))
        text, confidence, words = self._piece(audio)
        text = _checked(text, len(audio) / RATE)
        if not text:
            return "", []
        if words:
            return text, [
                {
                    "text": word["text"],
                    "start": word["timestamp"][0],
                    "end": min(len(audio) / RATE, word["timestamp"][1]),
                    "confidence": confidence,
                }
                for word in words
            ]
        return text, [
            {"text": text, "start": 0, "end": len(audio) / RATE, "confidence": confidence}
        ]


class Airband:
    """WhisperPipeline supplies timed chunks but no per-segment probabilities."""

    def __init__(self, root, device, options):
        genai = importlib.import_module("openvino_genai")
        self.model = genai.WhisperPipeline(str(root), device, **options)

    def __call__(self, audio):
        result = self.model.generate(
            audio, language="<|en|>", task="transcribe", return_timestamps=True
        )
        duration = len(audio) / RATE
        text = _checked(" ".join(result.texts), duration)
        segments: list[dict] = []
        chunks = result.chunks or []
        for i, chunk in enumerate(chunks):
            if not chunk.text.strip():
                continue
            start, end = float(chunk.start_ts), float(chunk.end_ts)
            # Whisper marks a missing closing timestamp with -1.
            if end == -1:
                end = float(chunks[i + 1].start_ts) if i + 1 < len(chunks) else duration
            # Keep the words in the full reading, but do not invent a timed span.
            if 0 <= start == end <= duration:
                continue
            if not 0 <= start < end < math.inf or start >= duration:
                raise ValueError
            end = min(end, duration)
            words = _checked(chunk.text, end - start)
            segments.append({"text": words, "start": start, "end": end, "confidence": None})
        return text, segments


def load(model, directory, *, word_timestamps=False):
    ov = importlib.import_module("openvino")
    core = ov.Core()
    # Require exactly one discrete card, even when integrated graphics are visible.
    (gpu,) = [
        d
        for d in core.available_devices
        if d.startswith("GPU")
        and core.get_property(d, "DEVICE_TYPE") == ov.properties.device.Type.DISCRETE
    ]
    options = {"NUM_STREAMS": "1", "PERFORMANCE_HINT": "LATENCY"}
    if model in ("cohere-transcribe-2", "cohere-transcribe-2-nano"):
        nano = model.endswith("-nano")
        return Cohere(
            directory / ("cohere-nano" if nano else "cohere"),
            core,
            gpu,
            options,
            nano=nano,
            word_timestamps=word_timestamps,
        )
    if model == "atc-whisper":
        return Airband(directory / "atc", gpu, options)
    raise ValueError


class DeviceFailure(Exception):
    """A fixed wire code, never a native diagnostic or a failed call."""


class Nvidia:
    """Keep the SQLite Cohere decoder warm for a sequence of replica windows."""

    def __init__(self, model, directory, *, word_timestamps=False):
        if model not in ("cohere-transcribe-2", "cohere-transcribe-2-nano"):
            raise ValueError
        self.torch = torch = importlib.import_module("torch")
        if torch.cuda.device_count() != 1 or not torch.cuda.is_bf16_supported(
            including_emulation=False
        ):
            raise DeviceFailure("card")
        torch.set_num_threads(1)
        if word_timestamps:
            importlib.import_module("torchaudio")
        self.words = word_timestamps
        # -I excludes the source tree. Load only the sibling shipped with this script.
        self.decode = runpy.run_path(str(Path(__file__).parents[1] / "cohere_batch.py"))["decode"]
        root = directory / ("cohere-nano" if model.endswith("-nano") else "cohere")
        transformers = importlib.import_module("transformers")
        self.processor = transformers.AutoProcessor.from_pretrained(root, local_files_only=True)
        try:
            self.model = transformers.AutoModelForSpeechSeq2Seq.from_pretrained(
                root,
                device_map="cuda",
                dtype=torch.bfloat16,
                use_kernels=False,
                local_files_only=True,
            ).eval()
        except torch.cuda.OutOfMemoryError as error:
            raise DeviceFailure("memory") from error

    def __call__(self, audio):
        try:
            with self.torch.inference_mode():
                [result] = self.decode(
                    self.model, self.processor, [audio], self.torch, word_timestamps=self.words
                )
        except self.torch.cuda.OutOfMemoryError as error:
            raise DeviceFailure("memory") from error
        except RuntimeError as error:
            raise DeviceFailure("device") from error
        text = _checked(result["text"], len(audio) / RATE)
        if not text:
            return "", []
        if result["complete"] is False:
            raise RejectedText
        if result["complete"] is not True:
            raise ValueError
        spans = result["words"] if self.words else [result]
        return text, [
            {
                "text": part["text"],
                "start": part["start"],
                "end": part["end"],
                "confidence": result["confidence"],
            }
            for part in spans
        ]


def run(model, source, replies, fdinfo=Path("/proc/self/fdinfo")):
    print('{"ready":true}', file=replies, flush=True)
    while header := source.read(4):
        size = int.from_bytes(header, "little")
        data = source.read(size)
        try:
            audio = np.frombuffer(data, "<f4")
            if len(header) != 4 or len(data) != size or not size or not np.isfinite(audio).all():
                raise ValueError
            text, segments = model(audio)
            memory = (
                model.torch.cuda.memory_reserved() / 2**20
                if isinstance(model, Nvidia)
                else _gpu_mib(fdinfo)
            )
            row = {"text": text, "segments": segments, "gpu_mib": memory}
            reply = json.dumps(row, allow_nan=False)
        except RejectedText:
            reply = '{"failure":"rejected_text"}'
        except INVALID:
            reply = '{"failure":"invalid_response"}'
        print(reply, file=replies, flush=True)


if __name__ == "__main__":
    os.environ.update(
        HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false"
    )
    # Keep native diagnostics and processor output off both the wire and the logs.
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as wire, open(os.devnull, "wb") as null:
        os.dup2(null.fileno(), 1)
        os.dup2(null.fileno(), 2)
        loader = Nvidia if sys.argv[1] == "--nvidia" else load
        args = sys.argv[2:] if loader is Nvidia else sys.argv[1:]
        try:
            reader = loader(args[0], Path(args[1]), word_timestamps="--word-timestamps" in args[2:])
            run(reader, sys.stdin.buffer, wire)
        except DeviceFailure as error:
            print(json.dumps({"failure": str(error)}), file=wire, flush=True)

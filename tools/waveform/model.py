"""Fit, export and check the local shape projection on invented cuts only."""

import base64
import sys
from hashlib import sha256
from pathlib import Path

import numpy as np

from airsweeper.synth.waveforms import PROFILES, SHAPES, cut
from airsweeper.viewer.signal_embedding import SignalEmbedding, _features

MODEL = Path(__file__).with_name("waveform.onnx.b64")


def _varint(n: int) -> bytes:
    return bytes([n]) if n < 128 else bytes([128 | (n & 127)]) + _varint(n >> 7)


def _field(number: int, value: int | str | bytes) -> bytes:
    # Small subset of the ONNX protobuf wire format: only positive integers
    # and length-delimited fields. No compiler or model library at runtime.
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _varint((number << 3) | 2) + _varint(len(data)) + data


def _value(name: str, *dims: int) -> bytes:
    shape = b"".join(_field(1, _field(1, d)) for d in dims)
    tensor = _field(1, 1) + _field(2, shape)
    return _field(1, name) + _field(2, _field(1, tensor))


def _tensor(name: str, data: np.ndarray) -> bytes:
    raw = np.round(data, 5).astype("<f4").tobytes()
    return _field(5, _field(1, data.size) + _field(2, 1) + _field(8, name) + _field(9, raw))


def _node(op: str, inputs: str, output: str, attr: bytes = b"") -> bytes:
    args = b"".join(_field(1, name) for name in inputs.split())
    return _field(1, args + _field(2, output) + _field(4, op) + attr)


def projection() -> bytes:
    """Fit a diagonal whitening projection to time-pooled spectral excess."""
    floor = 0.65  # keep the top 21 dB of each patch
    pooled = []
    for seed in range(32):
        for index in range(len(SHAPES)):
            patch, _ = _features(cut(index, seed, PROFILES[seed % len(PROFILES)]))
            pooled.append(np.maximum(patch.astype(float) - floor, 0).mean(axis=(0, 1, 2)))
    # Regularise near-empty bins rather than amplifying receiver noise.
    scale = 1 / np.maximum(np.std(pooled, axis=0), 0.02)
    axes = _field(5, _field(1, "axes") + _field(8, 2) + _field(20, 7))
    graph = (
        _node("Sub", "spectrogram floor", "excess")
        + _node("Relu", "excess", "peaks")
        + _node("ReduceMean", "peaks", "pooled", axes)
        + _node("Flatten", "pooled", "spectrum")
        + _node("Sub", "spectrum mean", "centred")
        + _node("Mul", "centred scale", "embedding")
        + _field(2, "airsweeper-shape")
        + _tensor("floor", np.array([floor]))
        + _tensor("mean", np.mean(pooled, axis=0))
        + _tensor("scale", scale)
        + _field(11, _value("spectrogram", 1, 1, 64, 128))
        + _field(12, _value("embedding", 1, 128))
    )
    return _field(1, 8) + _field(7, graph) + _field(8, _field(2, 13))


def evaluate() -> None:
    """Compare identical held-out queries with and without the learned block."""
    if MODEL.read_bytes() != base64.encodebytes(projection()):
        raise ValueError("packaged model differs from fit")
    worker = SignalEmbedding(MODEL.parent)
    print(worker.space)
    labels = np.tile(np.arange(len(SHAPES)), 8)

    def vectors(start: int, profile: str) -> np.ndarray:
        cuts = [cut(int(i), start + j, profile) for j, i in enumerate(labels)]
        return np.stack(worker.batch(cuts))

    gallery = vectors(1000, "reference")
    totals = np.zeros(2, dtype=int)
    for k, profile in enumerate(PROFILES):
        query = vectors(2000 + 128 * k, profile)
        hits = []
        for width in (4, 132):
            scores = query[:, :width] @ gallery[:, :width].T
            nearest = np.argsort(-scores, axis=1)[:, :5]
            hits.append(int(np.any(labels[nearest] == labels[:, None], axis=1).sum()))
        print(profile, "descriptors, hybrid:", *hits, "of", len(labels))
        totals += hits
    count = len(labels) * len(PROFILES)
    print("total descriptors, hybrid:", *totals, "of", count)
    if totals[1] < 0.9 * count or totals[1] - totals[0] < 0.05 * count:
        raise SystemExit("need at least 90% retrieval and five percentage points of gain")


if __name__ == "__main__":
    if sys.argv[1:] == ["export"]:
        data = projection()
        MODEL.write_bytes(base64.encodebytes(data))
        print(sha256(data).hexdigest())
    elif sys.argv[1:] == ["check"]:
        evaluate()
    else:
        raise SystemExit("expected export or check")

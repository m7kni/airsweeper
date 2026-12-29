"""Local waveform similarity for isolated, narrow signals, not identification.

Supply one active cut at 48 kS/s. The model takes a float32 `spectrogram`
[1, 1, 64 times, 128 frequencies] and returns a float32 `embedding` [1, 128].
Compare by dot product only within the same embedding space. Store `space`
with each vector. Nothing runs until the caller opts into local inference.
"""

from __future__ import annotations

import base64
import subprocess
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

SAMPLE_RATE_HZ = 48_000
SAMPLES = 8192


def _features(iq: NDArray[np.complex64]) -> tuple[NDArray[np.float32], NDArray[np.float64]]:
    if iq.shape != (SAMPLES,) or not np.iscomplexobj(iq) or not np.isfinite(iq).all():
        raise ValueError(f"expected {SAMPLES} finite complex samples")
    samples = iq.astype(np.complex128)
    amplitude = np.abs(samples)
    peak = amplitude.max()
    if peak == 0:
        raise ValueError("silent waveform")
    samples /= peak
    # The phase of the one-sample correlation follows a carrier shift even
    # across the FFT seam. Remove it before windowing, not by rounding bins.
    lag = np.vdot(samples[:-1], samples[1:])
    samples *= np.exp(-1j * np.arange(SAMPLES) * np.angle(lag))
    frames = samples.reshape(64, 128) * np.hanning(130)[1:-1]
    power = np.abs(np.fft.fftshift(np.fft.fft(frames), axes=1)) ** 2
    # Relative power over a fixed 60 dB range, clipped to [0, 1].
    patch = 1 + np.log10(np.maximum(power / power.max(), 1e-6)) / 6
    spectrum = power.sum(axis=0) / power.sum()
    offsets = np.arange(-64, 64) / 64
    # RMS bandwidth as a fraction of Nyquist, spectral concentration,
    # amplitude variation and mean relative power. No absolute tuning or gain.
    envelope = amplitude / peak
    physical = np.array(
        [
            np.sqrt(spectrum @ (offsets**2)),
            spectrum @ spectrum,
            envelope.std(),
            np.mean(envelope**2),
        ]
    )
    return patch[None, None].astype(np.float32), physical


MODEL_HASH = "b69640c61897338d883969d47ecb14a9f1a1627ccc616fdbff9c192310dddf6e"


class SignalEmbedding:
    """Use only the published local projection in the isolated CPU interpreter."""

    def __init__(self, folder: Path) -> None:
        self.python = folder / ".venv/bin/python"
        self.script = folder / "waveform_cpu.py"
        with (folder / "waveform.onnx.b64").open("rb") as source:
            encoded = source.read(4096)
        self._weights = base64.b64decode(b"".join(encoded.splitlines()), validate=True)
        if sha256(self._weights).hexdigest() != MODEL_HASH:
            raise ValueError("Unexpected waveform projection")
        self.space = f"waveform-v1:{MODEL_HASH}"

    def batch(self, cuts: Sequence[NDArray[np.complex64]]) -> list[NDArray[np.float32]]:
        """Share one bounded session across up to 128 cuts, preserving input order."""
        if not 1 <= len(cuts) <= 128:
            raise ValueError("expected 1 to 128 waveform cuts")
        features = [_features(iq) for iq in cuts]
        prefix = b"WFV1" + len(self._weights).to_bytes(4, "little") + self._weights
        request = prefix + b"".join(p.astype("<f4").tobytes() for p, _ in features)
        reply = subprocess.run(
            [self.python, "-I", self.script],
            input=request,
            capture_output=True,
            check=True,
            timeout=60,
            env={"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
        ).stdout
        if not reply.startswith(b"WFV1") or len(reply) != 4 + len(cuts) * 512:
            raise ValueError("invalid waveform worker reply")
        rows = np.frombuffer(reply, dtype="<f4", offset=4).astype(np.float32)
        return [
            self._combine(p, row)
            for (_, p), row in zip(features, rows.reshape(-1, 1, 128), strict=True)
        ]

    @staticmethod
    def _combine(physical: NDArray[np.float64], output: NDArray) -> NDArray[np.float32]:
        if output.shape != (1, 128) or output.dtype != np.float32 or not np.isfinite(output).all():
            raise ValueError("invalid waveform model output")
        learned = output[0].astype(np.float64)
        norm = np.linalg.norm(learned)
        if norm == 0:
            raise ValueError("zero waveform model output")
        vector = np.concatenate((physical / np.linalg.norm(physical), learned / norm))
        return (vector / np.sqrt(2)).astype(np.float32)

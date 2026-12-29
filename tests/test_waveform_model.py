"""Portable checks for the packaged projection and local binary boundary."""

import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import numpy as np
import pytest

from airsweeper.synth.waveforms import cut
from airsweeper.viewer.signal_embedding import SignalEmbedding
from tools.waveform import waveform_cpu
from tools.waveform.model import MODEL, projection


def test_packaged_projection_matches_invented_fit():
    model = SignalEmbedding(MODEL.parent)
    weights = projection()
    assert len(weights) < 1_000_000
    assert model.space == f"waveform-v1:{sha256(weights).hexdigest()}"


def test_reject_changed_model(tmp_path: Path):
    (tmp_path / MODEL.name).write_bytes(b"YWJj")
    with pytest.raises(ValueError, match="projection"):
        SignalEmbedding(tmp_path)


def test_local_batch_order_and_framing(monkeypatch):
    examples = [cut(3, 4111, "shift"), cut(13, 4112, "fade")]
    model = SignalEmbedding(MODEL.parent)
    # Stub just the other interpreter. The optional check-waveform recipe
    # exercises the same boundary and ranking with real ONNX Runtime.
    rows = np.zeros((2, 128), dtype="<f4")
    rows[0, 0] = rows[1, 1] = 1

    def run(command, *, input, **kwargs):
        assert input.startswith(b"WFV1")
        size = int.from_bytes(input[4:8], "little")
        assert model.space == f"waveform-v1:{sha256(input[8 : 8 + size]).hexdigest()}"
        assert len(input[8 + size :]) == 2 * 64 * 128 * 4
        return subprocess.CompletedProcess(command, 0, stdout=b"WFV1" + rows.tobytes())

    monkeypatch.setattr(subprocess, "run", run)
    a, b = model.batch(examples)
    assert a[4] == pytest.approx(2**-0.5) and b[5] == pytest.approx(2**-0.5)
    with pytest.raises(ValueError, match="128"):
        model.batch(examples * 65)


@pytest.mark.parametrize("bad", [b"WFV2", b"WFV1\x01\0\0\0xshort"])
def test_cpu_rejects_wrong_version_or_partial_patch(bad):
    result = subprocess.run(
        [sys.executable, "-I", waveform_cpu.__file__],
        input=bad,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode != 0 and not result.stdout
    assert b"invalid waveform" in result.stderr

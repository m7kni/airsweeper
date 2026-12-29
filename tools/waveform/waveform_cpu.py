"""One bounded WFV1 batch on a local CPU. Standalone on Python 3.12."""

import resource
import sys
from hashlib import sha256
from importlib import import_module


def main() -> None:
    """Read a self-contained model and patches, return only f32le rows."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (2**31, 2**31))
    resource.setrlimit(resource.RLIMIT_CPU, (45, 45))
    stream = sys.stdin.buffer
    header = stream.read(8)
    size = int.from_bytes(header[4:], "little")
    if len(header) != 8 or header[:4] != b"WFV1" or not 0 < size <= 1_000_000:
        raise ValueError("invalid waveform header")
    weights = stream.read(size)
    stride = 64 * 128 * 4
    data = stream.read(128 * stride + 1)
    if not data or len(data) % stride:
        raise ValueError("invalid waveform batch")
    if (
        sha256(weights).hexdigest()
        != "b69640c61897338d883969d47ecb14a9f1a1627ccc616fdbff9c192310dddf6e"
    ):
        raise ValueError("invalid waveform projection")
    import numpy as np

    runtime = import_module("onnxruntime")
    runtime.disable_telemetry_events()
    options = runtime.SessionOptions()
    options.intra_op_num_threads = 1
    session = runtime.InferenceSession(weights, options, providers=["CPUExecutionProvider"])
    reply = bytearray(b"WFV1")
    for patch in np.frombuffer(data, dtype="<f4").reshape(-1, 1, 1, 64, 128):
        (row,) = session.run(["embedding"], {"spectrogram": patch})
        if row.shape != (1, 128) or row.dtype != np.float32:
            raise ValueError("invalid waveform model output")
        reply.extend(row.astype("<f4").tobytes())
    sys.stdout.buffer.write(reply)


if __name__ == "__main__":
    main()

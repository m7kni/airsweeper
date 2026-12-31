"""Exercise continuous native inputs with invented carriers and no device access."""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from airsweeper.live.continuous import native
from airsweeper.sources import SourceError
from airsweeper.sources.airspy import Airspy, _Transfer
from airsweeper.sources.rtlsdr import RtlSdr
from airsweeper.sources.session import SessionConfig
from airsweeper.sources.synthetic_session import SyntheticStream
from tests.test_sources import Library, _install_program


class Callback(Library):
    def airspy_start_rx(self, device: Any, callback: Any, context: Any) -> int:
        self.callback = callback
        self.calls.append(("airspy_start_rx", 0))
        return 0

    def send(self, samples: np.ndarray, lost: int = 0) -> None:
        transfer = _Transfer(None, None, samples.ctypes.data, len(samples) // 2, lost, 2)
        self.callback(ctypes.pointer(transfer))


def test_airspy_continuous_callback() -> None:
    library = Callback()
    radio = Airspy(library=library, bias_t=False)
    config = SessionConfig(100_000_000, 2_500_000, 10)
    carrier = SyntheticStream(100_001_000, 126_000).start(config)
    data = np.frombuffer(native(next(carrier).iq, radio.describe()), "<i2")
    stream = radio.start(config)
    try:
        library.send(data)
        first = next(stream)
        assert first.iq.size == 1000 and first.first == 0
        assert native(first.iq, radio.describe()) == data[250_000:].tobytes()
        stream.retune(100_002_000)
        stream.set_gain(11)
        library.send(data)
        second = next(stream)
        assert second.first == 126_000 and second.discarded == 125_000
        assert second.config == SessionConfig(100_002_000, 2_500_000, 11)
        library.send(data, lost=1)
        with pytest.raises(SourceError, match="lost"):
            next(stream)
    finally:
        stream.stop()
        radio.close()
    assert library.calls.count(("airspy_start_rx", 0)) == 1
    assert [value for key, value in library.calls if key == "airspy_set_rf_bias"] == [0]


def test_unlimited_rtl_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_program(
        tmp_path,
        monkeypatch,
        """#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
assert "-n" not in sys.argv
payload = Path(__file__).with_name("invented").read_bytes()
os.write(1, payload[:103])
os.write(1, payload[103:])
time.sleep(30)
""",
    )
    radio = RtlSdr()
    config = SessionConfig(100_000_000, 2_048_000, 12.5)
    carrier = SyntheticStream(100_001_000, 105_000).start(config)
    raw = native(next(carrier).iq, radio.describe())
    (tmp_path / "invented").write_bytes(raw)
    stream = radio.start(config)
    try:
        got = bytearray()
        while len(got) < 5200:
            chunk = next(stream)
            assert chunk.first == len(got) // 2
            got.extend(native(chunk.iq, radio.describe()))
        assert got == raw[204800:]
        with pytest.raises(SourceError, match="new session"):
            stream.retune(100_002_000)
    finally:
        stream.stop()
    assert next(stream, None) is None

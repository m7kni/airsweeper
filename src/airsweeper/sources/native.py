"""Native callbacks for Airspy HF+ Discovery and HydraSDR RFOne.

ABI references: airspy/airspyhf 2e2bf92e (airspyhf.h, BSD-3-Clause) and
hydrasdr/hydrasdr-host a62d24fc (hydrasdr.h and RFOne, BSD-3-Clause/MIT).
Only the common prefix of the two transfer structures is read for HF+.
"""

from __future__ import annotations

import ctypes as c
import re
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any

from airsweeper.config import Radio
from airsweeper.sources.base import RadioInfo, SourceError
from airsweeper.sources.push import MAX_BLOCK, PushSource
from airsweeper.sources.session import SessionConfig


class _Transfer(c.Structure):
    _fields_ = [
        ("device", c.c_void_p),
        ("ctx", c.c_void_p),
        ("samples", c.c_void_p),
        ("count", c.c_int),
        ("dropped", c.c_uint64),
    ]


class _HydraTransfer(_Transfer):
    _fields_ = [("sample_type", c.c_int)]


_Callback = c.CFUNCTYPE(c.c_int, c.POINTER(_Transfer))


class Native(PushSource):
    """One explicitly selected receiver. Hold the callback until the library stops."""

    def __init__(self, radio: Radio) -> None:
        if radio.driver not in {"airspyhf", "hydrasdr"}:
            raise SourceError("unknown native receiver")
        if radio.serial and not re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]{1,16}", radio.serial):
            raise SourceError("expected a hexadecimal receiver serial")
        self.name = radio.driver
        self.hf = self.name == "airspyhf"
        self.device = c.c_void_p()
        self.callback = None
        try:
            self.library = c.CDLL(f"lib{self.name}.so.0")
        except OSError:
            raise SourceError(f"install lib{self.name}.so.0 separately") from None
        if radio.serial:
            self._call("open_sn", c.byref(self.device), c.c_uint64(int(radio.serial, 16)))
        else:
            self._call("open", c.byref(self.device))
        with ExitStack() as guard:
            guard.callback(self.close)
            if not self.hf:
                self._call("set_packing", self.device, c.c_uint8(0))
                self._call("set_rf_bias", self.device, c.c_uint8(0))
            count = c.c_uint32()
            self._call("get_samplerates", self.device, c.byref(count), c.c_uint32(0))
            if not 0 < count.value <= 1024:
                raise SourceError("invalid receiver sample rate count")
            rates = (c.c_uint32 * count.value)()
            self._call("get_samplerates", self.device, rates, count)
            self.rates = tuple(sorted(set(rates), reverse=True))
            if not 1000 <= self.rates[-1] <= self.rates[0] <= 1_000_000_000:
                raise SourceError("invalid receiver sample rate")
            guard.pop_all()

    def _call(self, operation: str, *args: Any) -> None:
        fn = getattr(self.library, f"{self.name}_{operation}", None)
        if fn is None or fn(*args) != 0:
            raise SourceError(f"{self.name} could not {operation}")

    def describe(self) -> RadioInfo:
        if self.hf:
            return RadioInfo(
                self.name,
                9000,
                260_000_000,
                self.rates,
                0.8,
                tuple(float(i) for i in range(-48, 1, 6)),
                "cf32_le",
            )
        return RadioInfo(
            self.name,
            24_000_000,
            1_800_000_000,
            self.rates,
            0.8,
            tuple(float(i) for i in range(22)),
            "ci16_le",
        )

    def _tune(self, centre_hz: int) -> None:
        info = self.describe()
        if not info.low_hz <= centre_hz <= info.high_hz or (
            self.hf and 31_000_000 < centre_hz < 60_000_000
        ):
            raise SourceError("frequency outside receiver tuning bands")
        self._call("set_freq", self.device, (c.c_uint32 if self.hf else c.c_uint64)(centre_hz))

    def _gain(self, gain: float) -> None:
        if gain not in self.describe().gains:
            raise SourceError("unsupported receiver gain")
        if self.hf:
            self._call("set_hf_att", self.device, c.c_uint8(int(-gain / 6)))
        else:
            self._call("set_linearity_gain", self.device, c.c_uint8(int(gain)))

    def _begin(self, config: SessionConfig, deliver: Callable[[bytes], None]) -> None:
        if self.callback is not None or not self.device:
            raise SourceError("receiver is not idle")
        if not self.hf:
            self._tune(config.centre_hz)
        self._call("set_samplerate", self.device, c.c_uint32(config.rate_hz))
        if self.hf:
            self._tune(config.centre_hz)
            self._call("set_hf_agc", self.device, c.c_uint8(0))
        else:
            self._call("set_sample_type", self.device, c.c_int(2))
        self._gain(config.gain)
        unit = 8 if self.hf else 4

        @_Callback
        def receive(pointer: Any) -> int:
            if pointer:
                t = pointer.contents
                correct = (
                    self.hf or c.cast(pointer, c.POINTER(_HydraTransfer)).contents.sample_type == 2
                )
                if correct and t.samples and 0 < t.count <= MAX_BLOCK // unit and not t.dropped:
                    deliver(c.string_at(t.samples, t.count * unit))
                    return 0
            deliver(b"")
            return -1

        self._call("start" if self.hf else "start_rx", self.device, receive, None)
        self.callback = receive

    def _end(self) -> None:
        if self.callback is not None:
            self._call("stop" if self.hf else "stop_rx", self.device)
            self.callback = None

    def close(self) -> None:
        if self.device:
            try:
                self._end()
            finally:
                device, self.device = self.device, c.c_void_p()
                self._call("close", device)

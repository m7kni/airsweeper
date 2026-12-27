"""Receive from bladeRF with the SoapySDR 0.8 C API and SoapyBladeRF 0.4.2.

The Debian Python binding is for a different interpreter. Use Device.h and Types.h
instead. Keep the driver filter fixed: other modules may probe networks, or open
radios that our native drivers already own.
"""

from __future__ import annotations

import ctypes as c
import math
import time
from collections.abc import Generator
from contextlib import ExitStack, closing, contextmanager
from ctypes import CDLL, POINTER, byref, c_char_p, c_double, c_int, c_longlong, c_size_t, c_void_p
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

import numpy as np

from airsweeper.sources.base import SETTLE_S, Capture, Pace, RadioInfo, SourceError, Writer

# SoapySDR/Constants.h and Errors.h
RX = 1
END_ABRUPT = 1 << 3
TIMEOUT = -1
OVERFLOW = -4


class _Range(c.Structure):
    _fields_ = [("minimum", c_double), ("maximum", c_double), ("step", c_double)]


class _Args(c.Structure):
    _fields_ = [("size", c_size_t), ("keys", POINTER(c_char_p)), ("vals", POINTER(c_char_p))]

    def get(self, name: bytes) -> bytes:
        return next((self.vals[i] for i in range(self.size) if self.keys[i] == name), b"")


def _library() -> CDLL:
    try:
        lib = CDLL("libSoapySDR.so.0.8")
        lib.SoapySDR_getABIVersion.argtypes = []
        lib.SoapySDR_getABIVersion.restype = c_char_p
        if lib.SoapySDR_getABIVersion() != b"0.8":
            raise SourceError("SoapySDR needs ABI 0.8")
        _bind(lib)
    except (OSError, AttributeError) as error:
        raise SourceError("SoapySDR 0.8 library missing or incompatible") from error
    # The default logger prints identifiers to stderr, even on success.
    lib.SoapySDR_setLogLevel(0)
    size = c_size_t()
    paths = lib.SoapySDR_listModules(byref(size))
    try:
        if not paths or not any(
            paths[i].endswith(b"libbladeRFSupport.so") for i in range(size.value)
        ):
            raise SourceError("SoapySDR bladeRF module missing: install soapysdr0.8-module-bladerf")
    finally:
        if paths:
            lib.SoapySDRStrings_clear(byref(paths), size)
    return lib


def _bind(lib: CDLL) -> None:
    def bind(name: str, result, *args) -> None:
        function = getattr(lib, "SoapySDR" + name)
        function.argtypes = list(args)
        function.restype = result

    device = c_void_p
    channel = (device, c_int, c_size_t)
    stream = (device, c_void_p)
    bind("_setLogLevel", None, c_int)
    bind("_listModules", POINTER(c_char_p), POINTER(c_size_t))
    bind("Strings_clear", None, POINTER(POINTER(c_char_p)), c_size_t)
    bind("KwargsList_clear", None, POINTER(_Args), c_size_t)
    bind("Kwargs_clear", None, POINTER(_Args))
    bind("_free", None, c_void_p)
    bind("Device_enumerateStrArgs", POINTER(_Args), c_char_p, POINTER(c_size_t))
    bind("Device_lastStatus", c_int)
    bind("Device_make", device, POINTER(_Args))
    bind("Device_unmake", c_int, device)
    bind("Device_getHardwareInfo", _Args, device)
    bind("Device_getFrequencyRange", POINTER(_Range), *channel, POINTER(c_size_t))
    bind("Device_getSampleRateRange", POINTER(_Range), *channel, POINTER(c_size_t))
    bind("Device_getGainRange", _Range, *channel)
    bind("Device_setGainMode", c_int, *channel, c.c_bool)
    bind("Device_setGain", c_int, *channel, c_double)
    bind("Device_getGain", c_double, *channel)
    bind("Device_setFrequency", c_int, *channel, c_double, POINTER(_Args))
    bind("Device_setSampleRate", c_int, *channel, c_double)
    bind("Device_getSampleRate", c_double, *channel)
    bind(
        "Device_setupStream",
        c_void_p,
        device,
        c_int,
        c_char_p,
        POINTER(c_size_t),
        c_size_t,
        POINTER(_Args),
    )
    bind("Device_activateStream", c_int, *stream, c_int, c_longlong, c_size_t)
    bind(
        "Device_readStream",
        c_int,
        *stream,
        POINTER(c_void_p),
        c_size_t,
        POINTER(c_int),
        POINTER(c_longlong),
        c.c_long,
    )
    bind("Device_deactivateStream", c_int, *stream, c_int, c_longlong)
    bind("Device_closeStream", c_int, *stream)


def _serials(lib: CDLL) -> list[str]:
    size = c_size_t()
    items = lib.SoapySDRDevice_enumerateStrArgs(b"driver=bladerf", byref(size))
    try:
        if lib.SoapySDRDevice_lastStatus():
            raise SourceError("SoapySDR bladeRF discovery failed; check USB access")
        found = []
        for i in range(size.value):
            if items[i].get(b"driver") != b"bladerf":
                continue
            raw = items[i].get(b"serial")
            if not raw or not raw.isalnum() or raw.upper() == b"ANY":
                raise SourceError("SoapySDR cannot identify the bladeRF; check USB permissions")
            found.append(raw.decode("ascii"))
        if len(set(found)) != len(found):
            raise SourceError("SoapySDR found indistinguishable bladeRF radios")
        return found
    finally:
        if items:
            lib.SoapySDRKwargsList_clear(items, size)


def serials() -> list[str]:
    """Return private selection keys, never the driver's labels."""
    return _serials(_library())


def _check(code: int, action: str) -> None:
    if code:
        raise SourceError(f"SoapySDR could not {action} on the bladeRF")


class Soapy:
    """One bladeRF, RX channel zero only."""

    def __init__(self, serial: str = "") -> None:
        lib = self._lib = _library()
        choices = _serials(lib)
        if not serial and len(choices) == 1:
            serial = choices[0]
        if serial not in choices:
            raise SourceError("select one available bladeRF by its full serial number")
        # Never treat config text as a comma-separated set of arbitrary driver settings.
        pair = c_char_p * 2
        args = _Args(2, pair(b"driver", b"serial"), pair(b"bladerf", serial.encode()))
        self._device = lib.SoapySDRDevice_make(byref(args))
        if not self._device:
            raise SourceError("SoapySDR cannot open bladeRF; check USB access and FPGA readiness")
        with ExitStack() as cleanup:
            cleanup.callback(self.close)
            hardware = lib.SoapySDRDevice_getHardwareInfo(self._device)
            try:
                if hardware.get(b"serial") != serial.encode():
                    raise SourceError("SoapySDR could not verify the selected bladeRF")
            finally:
                lib.SoapySDRKwargs_clear(byref(hardware))
            cleanup.pop_all()

    def close(self) -> None:
        if self._device:
            device, self._device = self._device, None
            _check(self._lib.SoapySDRDevice_unmake(device), "release the device")

    def _ranges(self, query) -> list[tuple[float, float]]:
        size = c_size_t()
        data = query(self._device, RX, 0, byref(size))
        try:
            if not data or not size.value:
                raise SourceError("SoapySDR cannot read bladeRF ranges; check FPGA readiness")
            return [(data[i].minimum, data[i].maximum) for i in range(size.value)]
        finally:
            self._lib.SoapySDR_free(data)

    def describe(self) -> RadioInfo:
        lib = self._lib
        low, high = self._ranges(lib.SoapySDRDevice_getFrequencyRange)[0]
        ranges = self._ranges(lib.SoapySDRDevice_getSampleRateRange)
        # SoapyBladeRF partitions a continuous range with suggested increments.
        rates = tuple(hz for hz in (2_000_000, 1_000_000) if any(a <= hz <= b for a, b in ranges))
        gain = lib.SoapySDRDevice_getGainRange(self._device, RX, 0)
        if (
            not rates
            or not 0 <= low < high < math.inf
            or not -200 <= gain.minimum <= gain.maximum <= 200
        ):
            raise SourceError("SoapySDR cannot determine usable bladeRF settings")
        step = max(1.0, gain.step)
        gains = tuple(
            gain.minimum + i * step for i in range(1 + int((gain.maximum - gain.minimum) / step))
        )
        return RadioInfo("soapy", math.ceil(low), math.floor(high), rates, 0.8, gains, "cf32_le")

    @contextmanager
    def _stream(self) -> Generator[int]:
        lib, device = self._lib, self._device
        # CF32 is normalised by the module. Its native CS16 full scale is 2048, not 32768.
        stream = lib.SoapySDRDevice_setupStream(device, RX, b"CF32", byref(c_size_t(0)), 1, None)
        if not stream:
            raise SourceError("SoapySDR could not set up bladeRF reception")
        try:
            _check(lib.SoapySDRDevice_activateStream(device, stream, 0, 0, 0), "activate reception")
            try:
                yield stream
            finally:
                _check(lib.SoapySDRDevice_deactivateStream(device, stream, 0, 0), "stop reception")
        finally:
            _check(lib.SoapySDRDevice_closeStream(device, stream), "close the stream")

    def capture(
        self, centre_hz: int, rate_hz: int, seconds: float, gain: float, path: Path
    ) -> Capture:
        lib = self._lib
        channel = (self._device, RX, 0)
        _check(lib.SoapySDRDevice_setSampleRate(*channel, rate_hz), "set the sample rate")
        actual = lib.SoapySDRDevice_getSampleRate(*channel)
        if not math.isfinite(actual) or round(actual) != rate_hz:
            raise SourceError("bladeRF did not accept the requested sample rate")
        _check(lib.SoapySDRDevice_setFrequency(*channel, centre_hz, None), "tune")
        _check(lib.SoapySDRDevice_setGainMode(*channel, False), "select manual gain")
        _check(lib.SoapySDRDevice_setGain(*channel, gain), "set gain")
        # SoapyBladeRF rounds to whole dB, and the available gain depends on tuning.
        applied = lib.SoapySDRDevice_getGain(*channel)
        if not math.isfinite(applied):
            raise SourceError("SoapySDR could not read the bladeRF gain")
        with path.open("wb") as out, self._stream() as stream:
            return self._receive(stream, rate_hz, seconds, applied, out)

    def _receive(
        self, stream: int, rate: int, seconds: float, gain: float, out: BinaryIO
    ) -> Capture:
        iq = np.empty(65536, dtype=np.complex64)
        buffer = c_void_p(iq.ctypes.data)
        flags, stamp = c_int(), c_longlong()
        # Bound the whole attempt too, in case each read returns only a few samples.
        deadline = time.monotonic() + 1.5 * seconds + 2.0

        def read(wanted: int) -> int:
            if time.monotonic() >= deadline:
                raise SourceError("bladeRF reception timeout")
            flags.value = 0
            size = min(wanted, iq.size)
            count = self._lib.SoapySDRDevice_readStream(
                self._device, stream, byref(buffer), size, byref(flags), byref(stamp), 1_000_000
            )
            if count == OVERFLOW or flags.value & END_ABRUPT:
                raise SourceError("bladeRF overflow: number of lost samples unknown")
            if count == TIMEOUT:
                raise SourceError("bladeRF reception timeout")
            if not 0 < count <= size:
                raise SourceError("bladeRF stream failed")
            return count

        pace = Pace(rate)
        wanted = round(rate * seconds)
        with closing(Writer(out)) as writer:
            settling = round(rate * SETTLE_S)
            while settling:
                settling -= read(settling)
            start = datetime.now(UTC)
            began = time.monotonic()
            kept = 0
            while kept < wanted:
                count = read(wanted - kept)
                pace.add(count)
                if writer.full():
                    raise SourceError("disk cannot keep up with bladeRF")
                if writer.problem:
                    raise writer.problem
                writer.put(iq[:count].astype("<c8", copy=False).tobytes())
                kept += count
            elapsed = time.monotonic() - began
            # SoapyBladeRF reports an overrun on the read AFTER the affected block.
            read(1)
        if writer.problem:
            raise writer.problem
        dropped, gaps = pace.finish()
        return Capture(kept, dropped, start, elapsed, gaps, gain=gain)

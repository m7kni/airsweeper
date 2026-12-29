"""Receive through the SoapySDR 0.8 C API (Device.h and Types.h).

Unconfigured discovery stays bladeRF-only. Other modules may probe networks or
open radios that our native drivers already own, so select and allow them explicitly.
"""

from __future__ import annotations

import ctypes as c
import math
import time
from collections.abc import Collection, Generator, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from ctypes import CDLL, POINTER, byref, c_char_p, c_double, c_int, c_longlong, c_size_t, c_void_p
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

import numpy as np

from airsweeper.config import Radio
from airsweeper.sources.base import SETTLE_S, Capture, Pace, RadioInfo, SourceError, Writer
from airsweeper.sources.session import IQChunk, SessionConfig

# SoapySDR/Constants.h and Errors.h
RX = 1
HAS_TIME = 1 << 2
END_ABRUPT = 1 << 3
TIMEOUT = -1
OVERFLOW = -4
BLADE = "bladerf"
BLADE_FILTER = {b"driver": b"bladerf"}
DEFAULT_DRIVERS = (BLADE,)


class _Range(c.Structure):
    _fields_ = [("minimum", c_double), ("maximum", c_double), ("step", c_double)]


class _Args(c.Structure):
    _fields_ = [("size", c_size_t), ("keys", POINTER(c_char_p)), ("vals", POINTER(c_char_p))]

    @classmethod
    def from_pairs(cls, pairs: Mapping[bytes, bytes]) -> _Args:
        array = c_char_p * len(pairs)
        return cls(len(pairs), array(*pairs), array(*pairs.values()))

    def pairs(self) -> dict[bytes, bytes]:
        return {self.keys[i]: self.vals[i] for i in range(self.size)}


def _library(driver: str) -> CDLL:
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
    if driver == BLADE:
        size = c_size_t()
        paths = lib.SoapySDR_listModules(byref(size))
        try:
            if not paths or not any(
                paths[i].endswith(b"libbladeRFSupport.so") for i in range(size.value)
            ):
                raise SourceError(
                    "SoapySDR bladeRF module missing: install soapysdr0.8-module-bladerf"
                )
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
    bind("Device_enumerate", POINTER(_Args), POINTER(_Args), POINTER(c_size_t))
    bind("Device_lastStatus", c_int)
    bind("Device_make", device, POINTER(_Args))
    bind("Device_unmake", c_int, device)
    bind("Device_getHardwareInfo", _Args, device)
    bind("Device_getNumChannels", c_size_t, device, c_int)
    bind("Device_getNativeStreamFormat", c_void_p, *channel, POINTER(c_double))
    bind("Device_getFrequencyRange", POINTER(_Range), *channel, POINTER(c_size_t))
    bind("Device_getSampleRateRange", POINTER(_Range), *channel, POINTER(c_size_t))
    bind("Device_getGainRange", _Range, *channel)
    bind("Device_hasGainMode", c.c_bool, *channel)
    bind("Device_setGainMode", c_int, *channel, c.c_bool)
    # SoapySDR 0.8.1 Device.h (1cf5a539), BSL-1.0. Returned strings belong to the caller.
    for source in ("ClockSource", "TimeSource"):
        bind("Device_set" + source, c_int, device, c_char_p)
        bind("Device_get" + source, c_void_p, device)
    for key in ("Bandwidth", "FrequencyCorrection"):
        bind("Device_set" + key, c_int, *channel, c_double)
        bind("Device_get" + key, c_double, *channel)
    for key in ("Antennas", "Gains"):
        bind("Device_list" + key, POINTER(c_char_p), *channel, POINTER(c_size_t))
    bind("Device_setAntenna", c_int, *channel, c_char_p)
    bind("Device_getAntenna", c_void_p, *channel)
    bind("Device_hasFrequencyCorrection", c.c_bool, *channel)
    bind("Device_setGainElement", c_int, *channel, c_char_p, c_double)
    bind("Device_getGainElement", c_double, *channel, c_char_p)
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


def _filters(
    driver: str,
    allowed_drivers: Collection[str],
    device_args: Mapping[str, str] | None,
    *,
    isolated: bool = False,
) -> dict[bytes, bytes]:
    if (
        not driver
        or isinstance(allowed_drivers, str)
        or driver not in allowed_drivers
        or "\0" in driver
    ):
        raise SourceError("SoapySDR driver is not allowed")
    options = dict(device_args or {})
    if not isolated and (driver == "sdrplay" or options.get("remote:driver") == "sdrplay"):
        raise SourceError("SoapySDR SDRplay needs a separate process")
    if "driver" in options or "serial" in options or "label" in options:
        raise SourceError("SoapySDR driver, serial and label are not device arguments")
    if any(not key or not val or "\0" in key or "\0" in val for key, val in options.items()):
        raise SourceError("invalid SoapySDR device arguments")
    if driver == "remote" and not options.get("remote", "").strip():
        raise SourceError("SoapyRemote requires an explicit endpoint")
    return {key.encode(): val.encode() for key, val in (options | {"driver": driver}).items()}


def _discover(lib: CDLL, filters: dict[bytes, bytes]) -> list[dict[bytes, bytes]]:
    size = c_size_t()
    items = lib.SoapySDRDevice_enumerate(byref(_Args.from_pairs(filters)), byref(size))
    try:
        _check(lib.SoapySDRDevice_lastStatus(), "discover radios")
        found = []
        for i in range(size.value):
            device = items[i].pairs()
            if any(device.get(key) != val for key, val in filters.items() if key != b"remote"):
                continue
            device.pop(b"label", None)
            # Keep the explicitly chosen endpoint, even if the module normalises it in discovery.
            found.append(device | filters)
        if len({frozenset(device.items()) for device in found}) != len(found):
            raise SourceError("SoapySDR found indistinguishable radios")
        return found
    finally:
        if items:
            lib.SoapySDRKwargsList_clear(items, size)


def devices(
    *,
    soapy_driver: str,
    allowed_drivers: Collection[str] = DEFAULT_DRIVERS,
    device_args: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Enumerate one allowed module. Returned selection arguments are private, not labels."""
    filters = _filters(soapy_driver, allowed_drivers, device_args)
    try:
        found = _discover(_library(soapy_driver), filters)
        if soapy_driver == BLADE:
            _blade_serials(found)
        return [{key.decode(): value.decode() for key, value in device.items()} for device in found]
    except UnicodeError:
        raise SourceError("SoapySDR returned invalid device arguments") from None


def _blade_serials(devices: list[dict[bytes, bytes]]) -> list[bytes]:
    serials = [device.get(b"serial", b"") for device in devices]
    if any(not raw.isalnum() or raw.upper() == b"ANY" for raw in serials):
        raise SourceError("SoapySDR cannot identify the bladeRF; check USB permissions")
    if len(set(serials)) != len(serials):
        raise SourceError("SoapySDR found indistinguishable bladeRF radios")
    return serials


def serials() -> list[str]:
    """Return private bladeRF selection keys for existing automatic discovery."""
    return [raw.decode("ascii") for raw in _blade_serials(_discover(_library(BLADE), BLADE_FILTER))]


def _check(code: int, action: str) -> None:
    if code:
        raise SourceError(f"SoapySDR could not {action}")


class Soapy:
    """Receive on one RX channel. An explicitly selected module must provide native CS16.

    Captures are little-endian and ``full_scale`` is the amplitude of one I or Q value
    at full scale. The legacy bladeRF caller still uses CF32 until its consumers can
    carry that scale through gain measurement, live DSP and SigMF metadata.
    """

    _isolated = False

    def __init__(
        self,
        serial: str = "",
        *,
        soapy_driver: str | None = None,
        channel: int = 0,
        allowed_drivers: Collection[str] = DEFAULT_DRIVERS,
        device_args: Mapping[str, str] | None = None,
        stream_args: Mapping[str, int] | None = None,
        settings: Radio | None = None,
    ) -> None:
        self._settings = settings or Radio("default", "soapy")
        self._agc = self._settings.agc
        self._chain: dict[str, object] = {}
        legacy = soapy_driver is None
        driver = BLADE if soapy_driver is None else soapy_driver
        filters = _filters(driver, allowed_drivers, device_args, isolated=self._isolated)
        if type(channel) is not int or channel < 0:
            raise SourceError("SoapySDR RX channel must be a non-negative integer")
        if legacy and device_args:
            raise SourceError("SoapySDR device arguments require an explicit driver")
        options = stream_args or {}
        if options and (
            driver != "remote"
            or set(options) - {"remote:mtu", "remote:window"}
            or any(type(val) is not int or not 0 < val < 2**31 for val in options.values())
        ):
            raise SourceError("invalid SoapyRemote stream arguments")
        self._stream_args = _Args.from_pairs(
            {k.encode(): str(v).encode() for k, v in options.items()}
        )
        lib = self._lib = _library(driver)
        self._driver = driver
        self._channel = channel
        choices = _discover(lib, filters)
        if driver == BLADE:
            keys = _blade_serials(choices)
            if legacy:
                choices = [BLADE_FILTER | {b"serial": key} for key in keys]
        if requested := serial.encode():
            choices = [item for item in choices if item.get(b"serial") == requested]
        if len(choices) != 1:
            raise SourceError(
                "select one available SoapySDR device by its exact selection arguments"
            )
        selected = choices[0]
        if not self._isolated and selected.get(b"remote:driver") == b"sdrplay":
            raise SourceError("SoapySDR SDRplay needs a separate process")
        self._device = lib.SoapySDRDevice_make(byref(_Args.from_pairs(selected)))
        if not self._device:
            raise SourceError("SoapySDR cannot open the device; check access and module readiness")
        with ExitStack() as cleanup:
            cleanup.callback(self.close)
            channels = lib.SoapySDRDevice_getNumChannels(self._device, RX)
            _check(lib.SoapySDRDevice_lastStatus(), "count RX channels")
            if channel >= channels:
                raise SourceError("SoapySDR RX channel is not available")
            if device_serial := selected.get(b"serial"):
                self._verify_serial(device_serial, required=driver == BLADE)
            self.full_scale = 1.0 if legacy else self._native_scale()
            self._format = "cf32_le" if legacy else "ci16_le"
            cleanup.pop_all()

    def _verify_serial(self, expected: bytes, *, required: bool) -> None:
        lib = self._lib
        hardware = lib.SoapySDRDevice_getHardwareInfo(self._device)
        try:
            _check(lib.SoapySDRDevice_lastStatus(), "verify the selected device")
            serial = hardware.pairs().get(b"serial")
            if (required or serial) and serial != expected:
                raise SourceError("SoapySDR could not verify the selected device")
        finally:
            lib.SoapySDRKwargs_clear(byref(hardware))

    def _native_scale(self) -> float:
        lib = self._lib
        full = c_double()
        name = lib.SoapySDRDevice_getNativeStreamFormat(
            self._device, RX, self._channel, byref(full)
        )
        try:
            if not name or c.string_at(name) != b"CS16":
                raise SourceError("SoapySDR RX channel does not provide native CS16")
            if not 0 < full.value <= 32768:
                raise SourceError("SoapySDR RX channel returned an invalid CS16 full scale")
            return full.value
        finally:
            if name:
                lib.SoapySDR_free(name)

    def close(self) -> None:
        if self._device:
            device, self._device = self._device, None
            _check(self._lib.SoapySDRDevice_unmake(device), "release the device")

    def _ranges(self, query) -> list[tuple[float, float, float]]:
        size = c_size_t()
        data = query(self._device, RX, self._channel, byref(size))
        try:
            if not data or not size.value:
                hint = "; check FPGA readiness" if self._driver == BLADE else ""
                raise SourceError(f"SoapySDR cannot read RX channel ranges{hint}")
            return [(data[i].minimum, data[i].maximum, data[i].step) for i in range(size.value)]
        finally:
            if data:
                self._lib.SoapySDR_free(data)

    def describe(self) -> RadioInfo:
        lib = self._lib
        low, high, _ = self._ranges(lib.SoapySDRDevice_getFrequencyRange)[0]
        ranges = self._ranges(lib.SoapySDRDevice_getSampleRateRange)
        rates = tuple(hz for hz in (2_000_000, 1_000_000) if self._supports_rate(hz, ranges))
        if not rates:
            rates = tuple(sorted({int(a) for a, b, _ in ranges if 0 < a <= b and a.is_integer()}))
        # Preserve the preferred rates first, but also report a supported override.
        requested = self._settings.rate_hz
        if requested and requested not in rates and self._supports_rate(requested, ranges):
            rates += (requested,)
        gain = lib.SoapySDRDevice_getGainRange(self._device, RX, self._channel)
        _check(lib.SoapySDRDevice_lastStatus(), "read the RX gain range")
        if (
            not rates
            or not 0 <= low < high < math.inf
            or not -200 <= gain.minimum <= gain.maximum <= 200
        ):
            raise SourceError("SoapySDR cannot determine usable RX settings")
        step = max(1.0, gain.step)
        gains = tuple(
            gain.minimum + i * step for i in range(1 + int((gain.maximum - gain.minimum) / step))
        )
        return RadioInfo(
            "soapy",
            math.ceil(low),
            math.floor(high),
            rates,
            0.8,
            gains,
            self._format,
            self.full_scale,
        )

    def _supports_rate(self, hz: int, ranges: list[tuple[float, float, float]]) -> bool:
        for low, high, step in ranges:
            if not low <= hz <= high:
                continue
            # SoapyBladeRF partitions a continuous range with suggested increments.
            if self._driver == BLADE or step <= 0:
                return True
            steps = (hz - low) / step
            if math.isfinite(steps) and abs(steps - round(steps)) < 1e-6:
                return True
        return False

    @contextmanager
    def _stream(self) -> Generator[int]:
        lib, device = self._lib, self._device
        fmt = b"CS16" if self._format == "ci16_le" else b"CF32"
        args = byref(self._stream_args) if self._stream_args.size else None
        stream = lib.SoapySDRDevice_setupStream(
            device, RX, fmt, byref(c_size_t(self._channel)), 1, args
        )
        if not stream:
            raise SourceError("SoapySDR could not set up reception")
        try:
            _check(lib.SoapySDRDevice_activateStream(device, stream, 0, 0, 0), "activate reception")
            try:
                yield stream
            finally:
                _check(lib.SoapySDRDevice_deactivateStream(device, stream, 0, 0), "stop reception")
        finally:
            _check(lib.SoapySDRDevice_closeStream(device, stream), "close the stream")

    def start(self, config: SessionConfig) -> _Session:
        """Receive until stopped, converting to normalised IQ only for session readers."""
        gain = self._configure(config.centre_hz, config.rate_hz, config.gain)
        return _Session(self, replace(config, gain=gain))

    def capture(
        self, centre_hz: int, rate_hz: int, seconds: float, gain: float, path: Path
    ) -> Capture:
        applied = self._configure(centre_hz, rate_hz, gain)
        with path.open("wb") as out, self._stream() as stream:
            return self._receive(stream, rate_hz, seconds, applied, out)

    def _names(self, key: str) -> list[bytes]:
        size = c_size_t()
        items = getattr(self._lib, "SoapySDRDevice_list" + key)(
            self._device, RX, self._channel, byref(size)
        )
        try:
            _check(self._lib.SoapySDRDevice_lastStatus(), "list " + key)
            return [items[i] for i in range(size.value)] if items else []
        finally:
            if items:
                self._lib.SoapySDRStrings_clear(byref(items), size)

    def _select(self, key: str, name: bytes) -> None:
        args = (self._device, RX, self._channel) if key == "Antenna" else (self._device,)
        _check(getattr(self._lib, "SoapySDRDevice_set" + key)(*args, name), "set " + key)
        actual = getattr(self._lib, "SoapySDRDevice_get" + key)(*args)
        try:
            _check(self._lib.SoapySDRDevice_lastStatus(), "read " + key)
            if not actual or c.string_at(actual) != name:
                raise SourceError("SoapySDR did not accept " + key)
        finally:
            if actual:
                self._lib.SoapySDR_free(actual)

    def _front_end(self) -> None:
        radio, lib = self._settings, self._lib
        channel = (self._device, RX, self._channel)
        if radio.antenna is not None or radio.antenna_port is not None:
            ports = self._names("Antennas")
            name = radio.antenna.encode() if radio.antenna is not None else None
            port = radio.antenna_port
            if port is not None:
                if not 0 <= port < len(ports) or (name and ports[port] != name):
                    raise SourceError(
                        "SoapySDR antenna_port is unavailable or does not match antenna"
                    )
                name = ports[port]
            if not name or name not in ports:
                raise SourceError("SoapySDR antenna unavailable")
            self._select("Antenna", name)
            self._chain["antenna_port"] = ports.index(name)
            self._chain["antenna"] = name.decode(errors="replace")
        if radio.ppm is not None:
            if not lib.SoapySDRDevice_hasFrequencyCorrection(*channel):
                raise SourceError("SoapySDR frequency correction unavailable")
            _check(lib.SoapySDRDevice_setFrequencyCorrection(*channel, radio.ppm), "set ppm")
            ppm = lib.SoapySDRDevice_getFrequencyCorrection(*channel)
            _check(lib.SoapySDRDevice_lastStatus(), "read ppm")
            if not math.isfinite(ppm):
                raise SourceError("invalid SoapySDR correction")
            self._chain["ppm"] = ppm
        if radio.bandwidth_hz is not None:
            _check(lib.SoapySDRDevice_setBandwidth(*channel, radio.bandwidth_hz), "set bandwidth")
            width = lib.SoapySDRDevice_getBandwidth(*channel)
            _check(lib.SoapySDRDevice_lastStatus(), "read bandwidth")
            if not 0 < width < math.inf:
                raise SourceError("invalid SoapySDR bandwidth")
            self._chain["bandwidth_hz"] = width

    def _stages(self) -> None:
        lib = self._lib
        names = self._names("Gains")
        selected = {}
        for key, gain in self._settings.gains.items():
            matches = [name for name in names if name.lower() == key.encode()]
            if len(matches) != 1:
                raise SourceError("SoapySDR gain stage unavailable: " + key)
            args = (self._device, RX, self._channel, matches[0])
            _check(lib.SoapySDRDevice_setGainElement(*args, gain), "set " + key)
            selected[key] = args
        applied = {}
        for key, args in selected.items():
            actual = lib.SoapySDRDevice_getGainElement(*args)
            _check(lib.SoapySDRDevice_lastStatus(), "read " + key)
            if not math.isfinite(actual):
                raise SourceError("invalid SoapySDR gain stage")
            applied[key] = actual
        self._chain["gains"] = applied

    def _configure(self, centre_hz: int, rate_hz: int, gain: float) -> float:
        lib = self._lib
        channel = (self._device, RX, self._channel)
        self._chain = {}
        for field, key in (("clock_source", "ClockSource"), ("time_source", "TimeSource")):
            if value := getattr(self._settings, field):
                self._select(key, value.encode())
                self._chain[field] = value
        _check(lib.SoapySDRDevice_setSampleRate(*channel, rate_hz), "set the sample rate")
        actual = lib.SoapySDRDevice_getSampleRate(*channel)
        if not math.isfinite(actual) or round(actual) != rate_hz:
            raise SourceError("SoapySDR did not accept the requested sample rate")
        self._front_end()
        _check(lib.SoapySDRDevice_setFrequency(*channel, centre_hz, None), "tune")
        if self._driver == BLADE or lib.SoapySDRDevice_hasGainMode(*channel):
            _check(lib.SoapySDRDevice_setGainMode(*channel, bool(self._agc)), "select gain mode")
        elif self._agc is not None:
            raise SourceError("SoapySDR RX channel has no adjustable gain mode")
        if self._settings.gains:
            self._stages()
        elif not self._agc:
            _check(lib.SoapySDRDevice_setGain(*channel, gain), "set gain")
        return self._read_gain()

    def _read_gain(self) -> float:
        # A module can round the request or apply a gain limit that changes with tuning.
        applied = self._lib.SoapySDRDevice_getGain(self._device, RX, self._channel)
        _check(self._lib.SoapySDRDevice_lastStatus(), "read the RX gain")
        if not math.isfinite(applied):
            raise SourceError("SoapySDR could not read the RX gain")
        return applied

    def _read(self, stream: int, iq: np.ndarray, wanted: int) -> tuple[int, int | None]:
        flags, stamp = c_int(), c_longlong()
        size = min(wanted, len(iq))
        count = self._lib.SoapySDRDevice_readStream(
            self._device,
            stream,
            byref(c_void_p(iq.ctypes.data)),
            size,
            byref(flags),
            byref(stamp),
            1_000_000,
        )
        if count == OVERFLOW or flags.value & END_ABRUPT:
            raise SourceError("SoapySDR overflow: number of lost samples unknown")
        if count == TIMEOUT:
            raise SourceError("SoapySDR reception timeout")
        if not 0 < count <= size:
            raise SourceError("SoapySDR stream failed")
        return count, stamp.value if flags.value & HAS_TIME else None

    def _receive(
        self, stream: int, rate: int, seconds: float, gain: float, out: BinaryIO
    ) -> Capture:
        integer = self._format == "ci16_le"
        iq = np.empty((65536, 2), dtype=np.int16 if integer else np.float32)
        little = "<i2" if integer else "<f4"
        # Bound the whole attempt too, in case each read returns only a few samples.
        deadline = time.monotonic() + 1.5 * seconds + 2.0

        def read(wanted: int) -> tuple[int, int | None]:
            if time.monotonic() >= deadline:
                raise SourceError("SoapySDR reception timeout")
            return self._read(stream, iq, wanted)

        pace = Pace(rate)
        wanted = round(rate * seconds)
        with closing(Writer(out)) as writer:
            settling = round(rate * SETTLE_S)
            while settling:
                settling -= read(settling)[0]
            start = datetime.now(UTC)
            began = time.monotonic()
            kept = 0
            global_index = None
            while kept < wanted:
                count, stamp = read(wanted - kept)
                if not kept and stamp is not None and stamp >= 0:
                    # Device time need not be UTC. Keep integer precision at large epochs.
                    global_index = (stamp * rate + 500_000_000) // 1_000_000_000
                pace.add(count)
                if writer.full():
                    raise SourceError("disk cannot keep up with SoapySDR")
                if writer.problem:
                    raise writer.problem
                writer.put(iq[:count].astype(little, copy=False).tobytes())
                kept += count
            elapsed = time.monotonic() - began
            # SoapyBladeRF reports an overrun on the read AFTER the affected block.
            read(1)
        if writer.problem:
            raise writer.problem
        dropped, gaps = pace.finish()
        chain = self._chain | {"channel": self._channel, "gain": gain}
        if self._agc is not None:
            chain["agc"] = self._agc
        return Capture(
            kept,
            dropped,
            start,
            elapsed,
            gaps,
            gain=gain,
            rf_chain=chain,
            global_index=global_index,
        )


class _Session(Iterator[IQChunk]):
    def __init__(self, source: Soapy, config: SessionConfig) -> None:
        self.source, self.config = source, config
        self.first = 0
        self.stopped = False
        self.settling = round(config.rate_hz * SETTLE_S)
        self.raw = np.empty(
            (65536, 2), dtype=np.int16 if source._format == "ci16_le" else np.float32
        )
        self.resources = ExitStack()
        self.stream = self.resources.enter_context(source._stream())

    def __next__(self) -> IQChunk:
        if self.stopped:
            raise StopIteration
        discarded = self.settling if self.first else 0
        while self.settling:
            self.settling -= self.source._read(self.stream, self.raw, self.settling)[0]
        count, _ = self.source._read(self.stream, self.raw, len(self.raw))
        iq = self.raw[:count].astype(np.float32).reshape(-1).view(np.complex64)
        iq /= self.source.full_scale
        iq.flags.writeable = False
        self.first += discarded
        chunk = IQChunk(self.first, self.config, iq, discarded=discarded)
        self.first += count
        return chunk

    def _change(self, config: SessionConfig) -> None:
        if self.stopped:
            raise SourceError("session has stopped")
        if config == self.config:
            return
        source = self.source
        channel = (source._device, RX, source._channel)
        if config.centre_hz != self.config.centre_hz:
            _check(
                source._lib.SoapySDRDevice_setFrequency(*channel, config.centre_hz, None), "tune"
            )
        else:
            if source._agc or source._settings.gains:
                raise SourceError(
                    "overall gain is unavailable during automatic or staged gain control"
                )
            _check(source._lib.SoapySDRDevice_setGain(*channel, config.gain), "set gain")
        try:
            self.config = replace(config, gain=source._read_gain())
        except SourceError:
            # The setter succeeded. The old tuning is no longer safe to publish.
            self.stop()
            raise
        self.settling = round(config.rate_hz * SETTLE_S)

    def retune(self, centre_hz: int) -> None:
        self._change(replace(self.config, centre_hz=centre_hz))

    def set_gain(self, gain: float) -> None:
        self._change(replace(self.config, gain=gain))

    def stop(self) -> None:
        self.stopped = True
        self.resources.close()

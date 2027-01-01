"""Receive through the SoapySDR 0.8 C API (Device.h and Types.h).

Automatic discovery names local modules only. Never probe a remote endpoint
unless it is configured explicitly.
"""

from __future__ import annotations

import ctypes as c
import math
import time
from collections.abc import Collection, Generator, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, contextmanager
from copy import copy
from ctypes import CDLL, POINTER, byref, c_char_p, c_double, c_int, c_longlong, c_size_t, c_void_p
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

import numpy as np

from airsweeper.config import (
    SDRPLAY_MAX_RATE_HZ,
    SDRPLAY_RATE_ERROR,
    ConfigError,
    Radio,
    check_power,
)
from airsweeper.reductions import GAIN_ERROR, Reductions, configured, model_name, rf_steps
from airsweeper.sources.base import SETTLE_S, Capture, Pace, RadioInfo, Sink, SourceError, Writer
from airsweeper.sources.session import IQChunk, SessionConfig
from airsweeper.sources.stay import Stay

# SoapySDR/Constants.h and Errors.h
RX = 1
HAS_TIME = 1 << 2
END_ABRUPT = 1 << 3
TIMEOUT = -1
OVERFLOW = -4
BLADE = "bladerf"
BLADE_FILTER = {b"driver": b"bladerf"}
DEFAULT_DRIVERS = (BLADE,)


class StreamOverflowError(SourceError):
    """An explicit driver overflow, distinct from an abrupt end of stream."""


class ReceptionTimeoutError(SourceError):
    """The driver or the capture deadline timed out."""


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
    bind("Device_getHardwareKey", c_void_p, device)
    for scope, args in (("", (device,)), ("Channel", channel)):
        bind("Device_write" + scope + "Setting", c_int, *args, c_char_p, c_char_p)
        bind("Device_read" + scope + "Setting", c_void_p, *args, c_char_p)
    bind("Device_getGainElementRange", _Range, *channel, c_char_p)
    bind("Device_getNumChannels", c_size_t, device, c_int)
    bind("Device_getNativeStreamFormat", c_void_p, *channel, POINTER(c_double))
    bind("Device_getFrequencyRange", POINTER(_Range), *channel, POINTER(c_size_t))
    bind("Device_getSampleRateRange", POINTER(_Range), *channel, POINTER(c_size_t))
    bind("Device_getGainRange", _Range, *channel)
    bind("Device_hasGainMode", c.c_bool, *channel)
    bind("Device_setGainMode", c_int, *channel, c.c_bool)
    bind("Device_getGainMode", c.c_bool, *channel)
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
    if any("bias" in key.lower() for key in options):
        raise SourceError("antenna power must stay off")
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
    """Receive on one RX channel. HackRF uses native CS8, other explicit modules CS16.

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
        if self._settings.bias_t and (
            not self._isolated or soapy_driver != "sdrplay" or self._settings.serial != serial
        ):
            raise SourceError("antenna power requires a named local SDRplay")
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
        if driver == "sdrplay" and b"mode" not in filters:
            choices = [item for item in choices if item.get(b"mode", b"ST") == b"ST"]
        if len(choices) != 1:
            raise SourceError(
                "select one available SoapySDR device by its exact selection arguments"
            )
        selected = choices[0]
        if not self._isolated and selected.get(b"remote:driver") == b"sdrplay":
            raise SourceError("SoapySDR SDRplay needs a separate process")
        module = (
            selected.get(b"remote:driver", driver.encode())
            if driver == "remote"
            else driver.encode()
        )
        self._play = module == b"sdrplay"
        self._hack = module == b"hackrf"
        self.stays = not self._play  # an SDRplay stays through its worker, see sdrplay.py
        self._dual = self._play and selected.get(b"mode") == b"DT"
        if any(b"bias" in key.lower() for key in selected):
            raise SourceError("unsafe device arguments")
        if self._play and driver == "sdrplay":
            selected = selected | {b"biasT_ctrl": b"false"}
        self._selected = selected
        self._open_selected(legacy=legacy)

    def _open_selected(self, *, legacy: bool = False) -> None:
        lib, selected = self._lib, self._selected
        self._device = lib.SoapySDRDevice_make(byref(_Args.from_pairs(selected)))
        if not self._device:
            raise SourceError("SoapySDR cannot open the device; check access and module readiness")
        with ExitStack() as cleanup:
            cleanup.callback(self.close)
            self._power_off()
            channels = self._channels = lib.SoapySDRDevice_getNumChannels(self._device, RX)
            _check(lib.SoapySDRDevice_lastStatus(), "count RX channels")
            if self._dual:
                if channels != 2:
                    raise SourceError("RSPduo dual mode requires two RX channels")
                for index in range(2):
                    self._setting(b"biasT_ctrl", False, channel=index)
            if self._channel >= channels:
                raise SourceError("SoapySDR RX channel is not available")
            if device_serial := selected.get(b"serial"):
                self._verify_serial(device_serial, required=self._driver in {BLADE, "hackrf"})
            self._model = self._rsp_model() if self._play else ""
            if self._dual and self._model != "RSPduo":
                raise SourceError("cannot verify RSPduo model")
            self._check_power_input()
            self.full_scale = 1.0 if legacy else self._native_scale()
            self._format = "cf32_le" if legacy else "ci8" if self._hack else "ci16_le"
            self._dtype = np.dtype({"cf32_le": "f4", "ci8": "i1", "ci16_le": "i2"}[self._format])
            cleanup.pop_all()

    def _check_power_input(self) -> None:
        radio = self._settings
        if not radio.bias_t:
            return
        try:
            check_power(radio)
        except ConfigError as error:
            raise SourceError(str(error)) from None
        inputs = {"RSPduo": "Tuner 2 50 ohm", "RSP1A": "RX", "RSP1B": "RX"}
        if (
            not self._isolated
            or self._driver != "sdrplay"
            or radio.driver != "sdrplay"
            or self._model not in inputs
            or radio.antenna != inputs[self._model]
            or radio.channel != self._channel
            or self._channel != int(self._dual)
            or self._selected.get(b"serial") != radio.serial.encode()
        ):
            raise SourceError("unsupported SDRplay antenna power input")
        self._verify_serial(radio.serial.encode(), required=True)

    def _power_off(self) -> None:
        if self._play:
            self._setting(b"biasT_ctrl", False)
        if self._hack:
            # SoapyHackRF names its global antenna supply setting bias_tx, even for RX.
            # Stock modules cache the request even when libhackrf reports failure.
            self._setting(b"bias_tx", False, verify=b"airsweeper_bias_off_verified")

    def _setting(
        self, key: bytes, enabled: bool, *, channel: int | None = None, verify: bytes | None = None
    ) -> None:
        lib = self._lib
        args = (self._device,) if channel is None else (self._device, RX, channel)
        scope = "" if channel is None else "Channel"
        value = b"true" if enabled else b"false"
        write = getattr(lib, "SoapySDRDevice_write" + scope + "Setting")
        read = getattr(lib, "SoapySDRDevice_read" + scope + "Setting")
        _check(write(*args, key, value), "set " + key.decode())
        for name, expected in [(key, value)] + ([(verify, b"true")] if verify else []):
            actual = read(*args, name)
            try:
                _check(lib.SoapySDRDevice_lastStatus(), "read " + name.decode())
                if not actual or c.string_at(actual) != expected:
                    raise SourceError("SoapySDR could not confirm " + name.decode())
            finally:
                if actual:
                    lib.SoapySDR_free(actual)

    def _verify_serial(self, expected: bytes, *, required: bool) -> None:
        lib = self._lib
        hardware = lib.SoapySDRDevice_getHardwareInfo(self._device)
        try:
            _check(lib.SoapySDRDevice_lastStatus(), "verify the selected device")
            fields = hardware.pairs()
            if self._settings.bias_t and fields.get(b"airsweeper_bias_checked") != b"true":
                raise SourceError("SDRplay cannot confirm antenna power")
            serial = fields.get(b"serial")
            if (required or serial) and serial != expected:
                raise SourceError("SoapySDR could not verify the selected device")
        finally:
            lib.SoapySDRKwargs_clear(byref(hardware))

    def _rsp_model(self) -> str:
        lib = self._lib
        key = lib.SoapySDRDevice_getHardwareKey(self._device)
        try:
            _check(lib.SoapySDRDevice_lastStatus(), "read SDRplay hardware key")
            model = model_name(c.string_at(key).decode(errors="replace")) if key else ""
        finally:
            if key:
                lib.SoapySDR_free(key)
        info = lib.SoapySDRDevice_getHardwareInfo(self._device)
        try:
            _check(lib.SoapySDRDevice_lastStatus(), "read SDRplay model")
            for name, value in info.pairs().items():
                if name.lower() in (b"hardware_version", b"model", b"hardware"):
                    other = model_name(value.decode(errors="replace"))
                    if model and other and model != other:
                        raise SourceError("conflicting SDRplay models")
                    model = model or other
        finally:
            lib.SoapySDRKwargs_clear(byref(info))
        return model

    def _hiz(self) -> bool | None:
        if self._model not in {"RSPduo", "RSP2"}:
            return None
        lib = self._lib
        port = lib.SoapySDRDevice_getAntenna(self._device, RX, self._channel)
        try:
            _check(lib.SoapySDRDevice_lastStatus(), "read SDRplay antenna")
            if port:
                name = c.string_at(port).lower().replace(b"-", b"").replace(b" ", b"")
                if b"hiz" in name:
                    return True
                if b"50ohm" in name or name in {b"antennaa", b"antennab", b"a", b"b"}:
                    return False
            return None
        finally:
            if port:
                lib.SoapySDR_free(port)

    def _native_scale(self) -> float:
        lib = self._lib
        full = c_double()
        name = lib.SoapySDRDevice_getNativeStreamFormat(
            self._device, RX, self._channel, byref(full)
        )
        try:
            if self._hack:
                if not name or c.string_at(name) != b"CS8" or full.value != 128:
                    raise SourceError("HackRF requires native CS8 at full scale 128")
                return full.value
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
        if self._play or self._hack:
            rates = tuple(
                sorted(
                    set(rates)
                    | {
                        int(end)
                        for a, b, _ in ranges
                        for end in (a, b)
                        if 0 < end <= 100_000_000 and end.is_integer()
                    },
                    reverse=True,
                )
            )
            if self._play:
                # The RSPduo advertises 10.66 MS/s but can fail to activate there.
                ceiling = 2_000_000 if self._dual else SDRPLAY_MAX_RATE_HZ
                rates = tuple(rate for rate in rates if rate <= ceiling)
                if ceiling not in rates and self._supports_rate(ceiling, ranges):
                    rates = (ceiling, *rates)
        if not rates or not 0 <= low < high < math.inf:
            raise SourceError("SoapySDR cannot determine usable RX settings")
        gains: tuple[float, ...] = ()
        if not self._play:
            gain = lib.SoapySDRDevice_getGainRange(self._device, RX, self._channel)
            _check(lib.SoapySDRDevice_lastStatus(), "read the RX gain range")
            if not -200 <= gain.minimum <= gain.maximum <= 200:
                raise SourceError("SoapySDR cannot determine usable RX settings")
            step = max(1.0, gain.step)
            gains = tuple(
                gain.minimum + i * step
                for i in range(1 + int((gain.maximum - gain.minimum) / step))
            )
        widths = ()
        if self._play:
            limit = self._settings.bandwidth_hz or (1_536_000 if self._dual else 8_000_000)
            widths = tuple((rate, min(limit, int(rate * 0.8))) for rate in rates)
        if self._hack:
            gains = tuple(float(i) for i in range(0, 103, 2))
        return RadioInfo(
            "soapy",
            math.ceil(low),
            math.floor(high),
            rates,
            0.8,
            gains,
            self._format,
            self.full_scale,
            widths,
            tuple(name.decode() for name in self._names("Gains"))
            if self._play or self._hack
            else (),
            self._channels,
            self._model,
            # A requested port is selected later, at capture time. Until then
            # do not advertise steps specific to the previously active port.
            self._hiz()
            if self._settings.antenna is None and self._settings.antenna_port is None
            else None,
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
        fmt = {"ci16_le": b"CS16", "ci8": b"CS8", "cf32_le": b"CF32"}[self._format]
        args = byref(self._stream_args) if self._stream_args.size else None
        stream = lib.SoapySDRDevice_setupStream(
            device, RX, fmt, byref(c_size_t(self._channel)), 1, args
        )
        if not stream:
            raise SourceError("SoapySDR could not set up reception")
        try:
            _check(lib.SoapySDRDevice_activateStream(device, stream, 0, 0, 0), "activate reception")
            try:
                if not self._settings.bias_t:
                    yield stream
                    return
                self._check_power_input()
                # Recheck the actual port after tuning and activation, including DT.
                port = lib.SoapySDRDevice_getAntenna(device, RX, self._channel)
                try:
                    _check(lib.SoapySDRDevice_lastStatus(), "check antenna power input")
                    if not port or c.string_at(port) != (self._settings.antenna or "").encode():
                        raise SourceError("SDRplay antenna changed")
                finally:
                    if port:
                        lib.SoapySDR_free(port)
                channel = self._channel if self._dual else None
                try:
                    self._setting(b"biasT_ctrl", True, channel=channel)
                    self._chain.update(bias_t_requested=True, bias_t=True)
                    yield stream
                finally:
                    self._setting(b"biasT_ctrl", False, channel=channel)
            finally:
                _check(lib.SoapySDRDevice_deactivateStream(device, stream, 0, 0), "stop reception")
        finally:
            _check(lib.SoapySDRDevice_closeStream(device, stream), "close the stream")

    def start(self, config: SessionConfig) -> _Session:
        """Receive until stopped, converting to normalised IQ only for session readers."""
        return _Session(self, self._configure(config))

    def capture(
        self,
        centre_hz: int,
        rate_hz: int,
        seconds: float,
        gain: float,
        path: Path,
        *,
        reductions: Reductions | None = None,
        stay: Stay | None = None,
    ) -> Capture:
        # Recorder retries the slice under the same lock. Never reuse a stale USB
        # handle or switch to another receiver when the original returns.
        if self._hack and not self._device:
            self._open_selected()
        try:
            applied = self._configure(SessionConfig(centre_hz, rate_hz, gain, reductions))
            with stay or path.open("wb") as out, self._stream() as stream:
                return self._receive(stream, rate_hz, seconds, applied.gain, out, stay=stay)
        except SourceError:
            if self._hack:
                self.close()
            raise

    def capture_pair(
        self,
        other: Radio,
        centres: list[int],
        rate_hz: int,
        seconds: float,
        paths: list[str],
        *,
        stays: Sequence[Stay] = (),
    ) -> list[Capture]:
        """Configure both tuners before activation. Only this object owns the device.

        Give a stay for each tuner in place of the paths to write consecutive files.
        """
        if not self._dual or self._channel != 0 or other.channel != 1:
            raise SourceError("need RSPduo channels 0 and 1 in mode DT")
        peer = copy(self)
        peer._settings, peer._channel, peer._agc = other, 1, other.agc
        if other.bias_t and (
            not self._settings.serial
            or self._settings.serial != other.serial
            or other.device_args != {"mode": "DT"}
        ):
            raise SourceError("antenna power requires matching RSPduo settings")
        peer._check_power_input()
        if peer._native_scale() != self.full_scale:
            raise SourceError("RSPduo scales differ")
        with ExitStack() as stack:
            channels = (self, peer)
            gains = [
                source._configure(SessionConfig(centre, rate_hz, 0)).gain
                for source, centre in zip(channels, centres, strict=True)
            ]
            files: list[Sink] = (
                [stack.enter_context(stay) for stay in stays]
                if stays
                else [stack.enter_context(Path(path).open("xb")) for path in paths]
            )
            streams = [stack.enter_context(source._stream()) for source in channels]
            # Separate streams keep timestamps, gaps and files local to each tuner.
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
            cancelled = Event()
            jobs = [
                pool.submit(
                    source._receive, stream, rate_hz, seconds, gain, out, cancelled, stay=stay
                )
                for source, stream, gain, out, stay in zip(
                    channels, streams, gains, files, stays or (None, None), strict=True
                )
            ]
            finished, unfinished = wait(jobs, return_when=FIRST_EXCEPTION)
            if unfinished:
                cancelled.set()
                # Report the original failure, not the other tuner's cancellation.
                for job in finished:
                    job.result()
            return [job.result() for job in jobs]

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
        if self._play or self._hack:
            if radio.antenna is not None or radio.antenna_port is not None:
                self._power_off()
            self._chain["bias_t"] = False
        for key, name in (("fm_notch", b"rfnotch_ctrl"), ("dab_notch", b"dabnotch_ctrl")):
            value = getattr(radio, key)
            if value is not None:
                self._setting(name, value, channel=self._channel if self._dual else None)
                self._chain[key] = value
        bandwidth = radio.bandwidth_hz or (1_536_000 if self._dual else None)
        if bandwidth is not None:
            _check(lib.SoapySDRDevice_setBandwidth(*channel, bandwidth), "set bandwidth")
            width = lib.SoapySDRDevice_getBandwidth(*channel)
            _check(lib.SoapySDRDevice_lastStatus(), "read bandwidth")
            if not 0 < width < math.inf:
                raise SourceError("invalid SoapySDR bandwidth")
            if self._dual and width > 1_536_000:
                raise SourceError("RSPduo filter too wide for two tuners")
            self._chain["bandwidth_hz"] = width

    def _stages(self, requested: dict[str, float]) -> None:
        lib = self._lib
        names = self._names("Gains")
        selected = {}
        for key, gain in requested.items():
            matches = [name for name in names if name.lower() == key.encode()]
            if len(matches) != 1:
                raise SourceError("SoapySDR gain stage unavailable: " + key)
            args = (self._device, RX, self._channel, matches[0])
            if self._play:
                limits = lib.SoapySDRDevice_getGainElementRange(*args)
                _check(lib.SoapySDRDevice_lastStatus(), "read gain reduction range")
                if not limits.minimum <= gain <= limits.maximum:
                    raise SourceError("gain reduction outside driver range")
            _check(lib.SoapySDRDevice_setGainElement(*args, gain), "set " + key)
            selected[key] = args
        applied = {}
        for key, args in selected.items():
            actual = lib.SoapySDRDevice_getGainElement(*args)
            _check(lib.SoapySDRDevice_lastStatus(), "read " + key)
            if not math.isfinite(actual):
                raise SourceError("invalid SoapySDR gain stage")
            if (self._play or key == "amp") and actual != requested[key]:
                raise SourceError("SoapySDR refused stage " + key)
            applied[key] = actual
        self._chain["gains"] = applied

    def _validate_step(self, centre_hz: int, choice: Reductions) -> None:
        try:
            available = rf_steps(self._model, centre_hz, hiz=self._hiz())
        except ValueError as error:
            raise SourceError(str(error)) from None
        if choice.rfgr not in available:
            raise SourceError("rfgr unavailable for this model, frequency or antenna")

    def _set_reductions(self, centre_hz: int, choice: Reductions) -> None:
        self._validate_step(centre_hz, choice)
        channel = (self._device, RX, self._channel)
        automatic = choice.ifgr is None
        if not self._lib.SoapySDRDevice_hasGainMode(*channel):
            raise SourceError("SDRplay requires adjustable IF gain mode")
        _check(self._lib.SoapySDRDevice_setGainMode(*channel, automatic), "select IF gain mode")
        self._stages(choice.stages())
        actual = self._lib.SoapySDRDevice_getGainMode(*channel)
        _check(self._lib.SoapySDRDevice_lastStatus(), "read IF gain mode")
        if actual != automatic:
            raise SourceError("SDRplay refused IF gain mode")
        self._chain["agc"] = automatic

    def _configure(self, config: SessionConfig) -> SessionConfig:
        centre_hz, rate_hz = config.centre_hz, config.rate_hz
        lib = self._lib
        channel = (self._device, RX, self._channel)
        self._chain = {}
        for field, key in (("clock_source", "ClockSource"), ("time_source", "TimeSource")):
            if value := getattr(self._settings, field):
                self._select(key, value.encode())
                self._chain[field] = value
        if self._dual and rate_hz > 2_000_000:
            raise SourceError("above 2 MS/s use one RSPduo tuner")
        if self._play and rate_hz > SDRPLAY_MAX_RATE_HZ:
            raise SourceError(SDRPLAY_RATE_ERROR)
        _check(lib.SoapySDRDevice_setSampleRate(*channel, rate_hz), "set the sample rate")
        actual = lib.SoapySDRDevice_getSampleRate(*channel)
        if not math.isfinite(actual) or round(actual) != rate_hz:
            raise SourceError("SoapySDR did not accept the requested sample rate")
        self._front_end()
        choice = config.reductions
        if self._play:
            if config.gain != 0 or self._settings.gain != "auto":
                raise SourceError(GAIN_ERROR)
            try:
                default = configured(self._settings.gains, agc=bool(self._agc))
            except ValueError as error:
                raise SourceError(str(error)) from None
            choice = choice or default
            if self._agc and choice.ifgr is not None:
                raise SourceError("IF AGC takes rfgr only, not ifgr")
            self._validate_step(centre_hz, choice)
        elif choice is not None:
            raise SourceError("RFGR and IFGR require SDRplay")
        _check(lib.SoapySDRDevice_setFrequency(*channel, centre_hz, None), "tune")
        if choice is not None:
            self._set_reductions(centre_hz, choice)
            return replace(
                config, reductions=choice, power="on" if self._settings.bias_t else "off"
            )
        if self._driver == BLADE or lib.SoapySDRDevice_hasGainMode(*channel):
            _check(lib.SoapySDRDevice_setGainMode(*channel, bool(self._agc)), "select gain mode")
        elif self._agc is not None:
            raise SourceError("SoapySDR RX channel has no adjustable gain mode")
        self._apply_gain(config.gain)
        return replace(config, gain=self._read_gain())

    def _apply_gain(self, gain: float) -> None:
        stages = self._settings.gains
        if self._hack:
            # The module's overall gain setter silently switches in the amplifier.
            if not stages:
                if not 0 <= gain <= 102:
                    raise SourceError("HackRF gain must be between 0 and 102")
                lna = min(40, 8 * int(gain // 8))
                stages = {"lna": lna, "vga": 2 * round((gain - lna) / 2)}
            self._stages({"amp": 0, "lna": stages.get("lna", 0), "vga": stages.get("vga", 0)})
        elif stages:
            self._stages(stages)
        elif not self._agc:
            _check(
                self._lib.SoapySDRDevice_setGain(self._device, RX, self._channel, gain), "set gain"
            )

    def _read_gain(self) -> float:
        # A module can round the request or apply a gain limit that changes with tuning.
        applied = self._lib.SoapySDRDevice_getGain(self._device, RX, self._channel)
        _check(self._lib.SoapySDRDevice_lastStatus(), "read the RX gain")
        if not math.isfinite(applied):
            raise SourceError("SoapySDR could not read the RX gain")
        return applied

    def _read(
        self, stream: int, iq: np.ndarray, wanted: int, timeout_us: int = 1_000_000
    ) -> tuple[int, int | None]:
        flags, stamp = c_int(), c_longlong()
        size = min(wanted, len(iq))
        count = self._lib.SoapySDRDevice_readStream(
            self._device,
            stream,
            byref(c_void_p(iq.ctypes.data)),
            size,
            byref(flags),
            byref(stamp),
            timeout_us,
        )
        if flags.value & END_ABRUPT:
            raise SourceError("SoapySDR overflow: number of lost samples unknown")
        if count == OVERFLOW:
            raise StreamOverflowError("SoapySDR overflow: number of lost samples unknown")
        if count == TIMEOUT:
            raise ReceptionTimeoutError("SoapySDR reception timeout")
        if not 0 < count <= size:
            raise SourceError("SoapySDR stream failed")
        return count, stamp.value if flags.value & HAS_TIME else None

    def _receive(
        self,
        stream: int,
        rate: int,
        seconds: float,
        gain: float,
        out: Sink,
        cancelled: Event | None = None,
        *,
        stay: Stay | None = None,
    ) -> Capture:
        iq = np.empty((65536, 2), dtype=self._dtype)
        little = self._dtype.newbyteorder("<")
        # Bound the whole attempt too, in case each read returns only a few samples.
        deadline = time.monotonic() + 1.5 * seconds + 2.0

        def read(wanted: int) -> tuple[int, int | None]:
            if cancelled is not None and cancelled.is_set():
                raise SourceError("RSPduo companion stream stopped")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ReceptionTimeoutError("SoapySDR reception timeout")
            timeout_us = min(1_000_000, int(remaining * 1_000_000)) if self._dual else 1_000_000
            return self._read(stream, iq, wanted, timeout_us)

        pace = Pace(rate)
        chain = self._chain | {"channel": self._channel}
        if not self._play:
            chain["gain"] = gain
        if not self._play and self._agc is not None:
            chain["agc"] = self._agc
        facts: dict[str, Any] = {"gain": None if self._play else gain, "rf_chain": chain}
        if stay:
            stay.pace, stay.facts = pace, facts
        wanted = round(rate * seconds)
        with closing(Writer(out)) as writer:
            settling = prefix = round(rate * SETTLE_S)
            while settling:
                try:
                    settling -= read(settling)[0]
                except StreamOverflowError:
                    if not self._dual:
                        raise
                    # The first tuner may overrun while its peer activates. Discard
                    # a whole new prefix, without moving either capture deadline.
                    settling = prefix
            start = datetime.now(UTC)
            began = time.monotonic()
            kept = 0
            global_index = None
            expected = 0
            while kept < wanted:
                count, stamp = read(wanted - kept)
                if stamp is not None and stamp >= 0:
                    # Device time need not be UTC. Keep integer precision at large epochs.
                    index = (stamp * rate + 500_000_000) // 1_000_000_000
                    if not kept:
                        global_index = facts["global_index"] = index
                        expected = index
                    if self._dual and global_index is not None:
                        if index < expected:
                            raise SourceError("RSPduo sample clock moved backwards")
                        pace.lose(index - expected)
                        expected = index + count
                elif self._dual and global_index is not None:
                    raise SourceError("RSPduo sample clock disappeared")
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
        if gaps and dropped is None:
            dropped = sum(length for _, length in gaps)
        return Capture(
            kept,
            dropped,
            start,
            elapsed,
            gaps,
            **facts,
        )


class _Session(Iterator[IQChunk]):
    def __init__(self, source: Soapy, config: SessionConfig) -> None:
        self.source, self.config = source, config
        self.first = 0
        self.stopped = False
        self.settling = round(config.rate_hz * SETTLE_S)
        self.raw = np.empty((65536, 2), dtype=source._dtype)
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
        if config.reductions is not None:
            source._validate_step(config.centre_hz, config.reductions)
        if config.centre_hz != self.config.centre_hz:
            _check(
                source._lib.SoapySDRDevice_setFrequency(*channel, config.centre_hz, None), "tune"
            )
        elif config.reductions is None:
            if source._agc or source._settings.gains:
                raise SourceError(
                    "overall gain is unavailable during automatic or staged gain control"
                )
            source._apply_gain(config.gain)
        try:
            if config.reductions is not None:
                source._set_reductions(config.centre_hz, config.reductions)
                self.config = config
            else:
                self.config = replace(config, gain=source._read_gain())
        except SourceError:
            # The setter succeeded. The old tuning is no longer safe to publish.
            self.stop()
            raise
        self.settling = round(config.rate_hz * SETTLE_S)

    def retune(self, centre_hz: int) -> None:
        self._change(replace(self.config, centre_hz=centre_hz))

    def set_gain(self, gain: float) -> None:
        if self.source._play:
            raise SourceError(GAIN_ERROR)
        self._change(replace(self.config, gain=gain))

    def set_reductions(self, choice: Reductions) -> None:
        if not self.source._play:
            raise SourceError("RFGR and IFGR require SDRplay")
        self._change(replace(self.config, reductions=choice))

    def stop(self) -> None:
        self.stopped = True
        self.resources.close()

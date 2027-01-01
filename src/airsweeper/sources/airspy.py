"""Airspy R2 and Mini, through libairspy.

The library is called directly, not through airspy_rx, because that program ends with success after a short write and
never says that samples were dropped. The library drops them when it is not served for some 50 ms, before any
program sees them, so no buffer of ours can prevent that. It counts them, and the clock is a check on the count.
"""

from __future__ import annotations

import ctypes
import re
import time
from collections.abc import Callable
from contextlib import closing
from ctypes import CFUNCTYPE, POINTER, byref, c_char_p, c_int, c_uint8, c_uint32, c_uint64, c_void_p
from ctypes.util import find_library
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from airsweeper.sources.base import SETTLE_S, Capture, Pace, RadioInfo, SourceError, Writer
from airsweeper.sources.push import MAX_BLOCK, Incoming, PushSource
from airsweeper.sources.session import SessionConfig
from airsweeper.sources.stay import Stay

INT16_IQ = 2
OK = 0
MAX_GAIN = 21


class _Identity(ctypes.Structure):
    _fields_ = (("part_id", c_uint32 * 2), ("serial_no", c_uint32 * 4))


class _Transfer(ctypes.Structure):
    _fields_ = (
        ("device", c_void_p),
        ("ctx", c_void_p),
        ("samples", c_void_p),
        ("sample_count", c_int),
        ("dropped_samples", c_uint64),
        ("sample_type", c_int),
    )


_Callback = CFUNCTYPE(c_int, POINTER(_Transfer))


def _library() -> Any:
    name = find_library("airspy")
    if name is None:
        raise SourceError("libairspy is not installed")
    library = ctypes.CDLL(name)
    library.airspy_error_name.restype = c_char_p
    return library


def serials() -> list[str]:
    try:
        library = _library()
    except SourceError, OSError:
        return []
    found = (c_uint64 * 16)()
    count = library.airspy_list_devices(found, 16)
    return [f"{found[i]:016x}" for i in range(max(0, count))]


class Airspy(PushSource):
    def __init__(
        self, serial: str = "", library: Any = None, *, bias_t: bool | None = None
    ) -> None:
        if bias_t and (
            bias_t is not True
            or not re.fullmatch(r"[0-9a-fA-F]{16}", serial)
            or not int(serial, 16)
        ):
            raise SourceError("antenna power needs a full Airspy serial")
        self._bias_t = bias_t
        self._powered = False
        if serial and re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]{1,16}", serial) is None:
            raise SourceError("an Airspy serial needs 1 to 16 hexadecimal digits")
        self._library = library or _library()
        self._device = c_void_p()
        if serial:
            number = c_uint64(int(serial, 16))
            result = self._library.airspy_open_sn(byref(self._device), number)
        else:
            result = self._library.airspy_open(byref(self._device))
        if result != OK:
            raise SourceError(f"cannot open the Airspy: {self._say(result)}")
        try:
            self._power(False)
            if bias_t:
                self._verify(int(serial, 16))
            # airspyone_host v1.0.10 airspy.h: 0 disables USB sample packing.
            self._check(self._library.airspy_set_packing(self._device, c_uint8(0)))
            self._check(self._library.airspy_set_sample_type(self._device, c_int(INT16_IQ)))
        except BaseException:
            self.close()
            raise

    def _verify(self, number: int) -> None:
        # airspy_info prints words 2 and 3, most significant word first.
        found = (c_uint64 * 64)()
        identity = _Identity()
        try:
            count = self._library.airspy_list_devices(found, len(found))
            status = self._library.airspy_board_partid_serialno_read(self._device, byref(identity))
        except AttributeError:
            raise SourceError("Airspy cannot check serial for antenna power") from None
        words = identity.serial_no
        if (
            not 0 < count < len(found)
            or found[:count].count(number) != 1
            or status != OK
            or (words[2] << 32 | words[3]) != number
        ):
            raise SourceError("Airspy antenna power needs one matching serial")

    def _power(self, enabled: bool) -> None:
        if enabled:
            self._powered = True  # even an unsuccessful write needs a reset
        try:
            status = self._library.airspy_set_rf_bias(self._device, c_uint8(enabled))
        except AttributeError:
            raise SourceError("Airspy cannot control antenna power") from None
        if status != OK:
            raise SourceError(f"Airspy refused antenna power setting: {self._say(status)}")
        self._powered = enabled

    def _start(self, callback: Any) -> None:
        if self._powered:
            raise SourceError("reopen Airspy after failed antenna power reset")
        try:
            if self._bias_t:
                self._power(True)
            self._check(self._library.airspy_start_rx(self._device, callback, None))
        except BaseException:
            if self._powered:
                self._power(False)
            raise

    def _say(self, code: int) -> str:
        text = self._library.airspy_error_name(c_int(code))
        return text.decode() if text else f"error {code}"

    def _check(self, code: int) -> None:
        if code != OK:
            raise SourceError(f"the Airspy refused a setting: {self._say(code)}")

    def describe(self) -> RadioInfo:
        count = c_uint32()
        self._check(self._library.airspy_get_samplerates(self._device, byref(count), c_uint32(0)))
        rates = (c_uint32 * count.value)()
        self._check(self._library.airspy_get_samplerates(self._device, rates, count))
        best_first = tuple(sorted((int(r) for r in rates), reverse=True))
        gains = tuple(float(g) for g in range(MAX_GAIN + 1))
        # The Mini's upper edge rolls off above +950 kHz at 3 MS/s. Keep the
        # symmetric flat part only for the measured Mini rate pair, not the R2.
        widths = ((3_000_000, 1_900_000),) if best_first == (6_000_000, 3_000_000) else ()
        return RadioInfo(
            "airspy", 24_000_000, 1_766_000_000, best_first, 0.8, gains, "ci16_le", widths_hz=widths
        )

    def _tune(self, centre_hz: int) -> None:
        if not 24_000_000 <= centre_hz <= 1_766_000_000:
            raise SourceError("frequency outside Airspy range")
        self._check(self._library.airspy_set_freq(self._device, c_uint32(centre_hz)))

    def _gain(self, gain: float) -> None:
        if not 0 <= gain <= MAX_GAIN or not float(gain).is_integer():
            raise SourceError("Airspy needs a whole gain step from 0 to 21")
        self._check(self._library.airspy_set_linearity_gain(self._device, c_uint8(int(gain))))

    def start(self, config: SessionConfig) -> Incoming:
        power = "on" if self._bias_t else "off" if self._bias_t is False else ""
        return super().start(replace(config, power=power))

    def _begin(self, config: SessionConfig, deliver: Callable[[bytes], None]) -> None:
        library, device = self._library, self._device
        self._check(library.airspy_set_samplerate(device, c_uint32(config.rate_hz)))
        self._gain(config.gain)
        self._tune(config.centre_hz)

        def receive(pointer: Any) -> int:
            transfer = pointer.contents
            size = transfer.sample_count * 4
            if transfer.dropped_samples or not transfer.samples or not 0 < size <= MAX_BLOCK:
                deliver(b"")  # wake the consumer with a terminal loss, never bridge the gap
                return -1
            deliver(ctypes.string_at(transfer.samples, size))
            return 0

        self._callback = _Callback(receive)
        self._start(self._callback)

    def _end(self) -> None:
        try:
            if self._powered:
                self._power(False)
        finally:
            self._check(self._library.airspy_stop_rx(self._device))

    def capture(
        self,
        centre_hz: int,
        rate_hz: int,
        seconds: float,
        gain: float,
        path: Path,
        *,
        stay: Stay | None = None,
    ) -> Capture:
        library, device = self._library, self._device
        if rate_hz < 1_000_000:  # the library would take it for a place in its own list
            raise SourceError("an Airspy needs a rate of at least 1 million samples a second")
        # it need not be one that the radio lists: a Mini lists 6 and 3 million but also gives 10
        self._check(library.airspy_set_samplerate(device, c_uint32(rate_hz)))
        self._check(
            library.airspy_set_linearity_gain(device, c_uint8(round(min(max(gain, 0), MAX_GAIN))))
        )
        self._check(library.airspy_set_freq(device, c_uint32(centre_hz)))
        wanted = round(seconds * rate_hz)
        skip = round(SETTLE_S * rate_hz)
        left = wanted
        first = 0.0
        pace = Pace(rate_hz, driver_tells=True)
        chain: dict[str, object] = (
            {"bias_t_requested": True, "bias_t": True} if self._bias_t else {"bias_t": False}
        )
        if stay:
            stay.pace, stay.facts = pace, {"rf_chain": chain}
        # Open the file before starting the radio. Its callback runs on libairspy's thread, so another thread writes.
        with stay or path.open("wb") as out, closing(Writer(out)) as writer:

            def receive(pointer: Any) -> int:
                nonlocal skip, left, first
                transfer = pointer.contents
                count = transfer.sample_count
                begin = min(skip, count)
                skip -= begin
                if skip:
                    return 0
                if first:
                    pace.lose(transfer.dropped_samples)
                else:
                    first = time.time()
                taken = min(count - begin, left)
                if taken > 0:
                    if writer.full():
                        pace.lose(count - begin)  # all of it: the recording goes on with the next
                    else:
                        writer.put(ctypes.string_at(transfer.samples + 4 * begin, 4 * taken))
                        pace.add(taken)
                        left -= taken
                return 0 if left > 0 else -1

            callback = _Callback(receive)
            limit = time.monotonic() + 1.2 * seconds + 5
            self._start(callback)
            try:
                while left > 0 and not writer.problem and time.monotonic() < limit:
                    if stay and stay.over():
                        break
                    time.sleep(0.02)
            finally:
                self._end()
            elapsed = time.time() - first if first else 0.0
        if writer.problem:
            raise writer.problem
        if left == wanted:
            raise SourceError("the Airspy gave no samples before the capture deadline")
        dropped, gaps = pace.finish()
        start = datetime.fromtimestamp(first, UTC)
        return Capture(
            wanted - left,
            dropped,
            start,
            elapsed,
            gaps,
            rf_chain=chain,
        )

    def close(self) -> None:
        try:
            if self._powered:
                self._power(False)
        finally:
            self._library.airspy_close(self._device)

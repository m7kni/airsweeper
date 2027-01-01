"""Radios and other places that samples come from."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Protocol, cast, runtime_checkable

from airsweeper.config import Config, ConfigError, Radio, check_power
from airsweeper.reductions import Reductions
from airsweeper.sources import lock
from airsweeper.sources.base import Capture, RadioInfo, Source, SourceError
from airsweeper.sources.session import SessionConfig, SourceSession
from airsweeper.sources.stay import Stay

DRIVERS = ("airspy", "airspyhf", "hydrasdr", "ka9q", "rtlsdr", "soapy", "sdrplay", "synthetic")
# "run" tells its recorders what it found, because a radio that one of them holds cannot be asked again
FOUND = "AIRSWEEPER_FOUND"


@runtime_checkable
class _Streaming(Protocol):
    def start(self, config: SessionConfig) -> SourceSession: ...


class Staying(Protocol):
    def capture(
        self,
        centre_hz: int,
        rate_hz: int,
        seconds: float,
        gain: float,
        path: Path,
        *,
        stay: Stay | None = None,
    ) -> Capture: ...


class Locked:
    """A source that keeps its radio's lock until it is closed."""

    def __init__(self, source: Source, held: lock.Planned | lock.Live) -> None:
        self._source, self.held = source, held
        self._session: SourceSession | None = None

    @property
    def streaming(self) -> bool:
        """Only file-only drivers need the legacy live capture adapter."""
        return isinstance(self._source, _Streaming)

    def start(self, config: SessionConfig) -> SourceSession:
        """Start a continuous stream under this radio's existing claim."""
        if not isinstance(self._source, _Streaming):
            raise SourceError("this driver does not provide a streaming session")
        if self._session is not None:
            self._session.stop()
        session: SourceSession = self._source.start(config)
        self._session = session
        return session

    @property
    def stays(self) -> bool:
        """Whether capture can write consecutive files from one reception."""
        return bool(getattr(self._source, "stays", False))

    def describe(self) -> RadioInfo:
        return self._source.describe()

    def capture(
        self,
        centre_hz: int,
        rate_hz: int,
        seconds: float,
        gain: float | Reductions,
        path: Path,
        *,
        stay: Stay | None = None,
    ) -> Capture:
        if self._session is not None:
            self._session.stop()
            self._session = None
        if isinstance(gain, Reductions):
            from airsweeper.sources.sdrplay import SDRplay

            if not isinstance(self._source, SDRplay):
                raise SourceError("RFGR and IFGR require SDRplay")
            return self._source.capture(centre_hz, rate_hz, seconds, gain, path, stay=stay)
        if stay is not None:
            return cast(Staying, self._source).capture(
                centre_hz, rate_hz, seconds, gain, path, stay=stay
            )
        return self._source.capture(centre_hz, rate_hz, seconds, gain, path)

    def capture_pair(
        self,
        other: Radio,
        centres: tuple[int, int],
        rate_hz: int,
        seconds: float,
        paths: tuple[Path, Path],
        *,
        stays: Sequence[Stay] = (),
    ) -> tuple[Capture, Capture]:
        """Capture on both RSPduo tuners under the single service lock."""
        from airsweeper.sources.sdrplay import SDRplay

        if not isinstance(self._source, SDRplay) or self._session is not None:
            raise SourceError("need an idle RSPduo")
        return self._source.capture_pair(other, centres, rate_hz, seconds, paths, stays=stays)

    def close(self) -> None:
        try:
            try:
                if self._session is not None:
                    self._session.stop()
            finally:
                self._source.close()
        finally:
            self.held.close()


def open_source(
    radio: Radio, *, live: lock.Live | None = None, inherited: Sequence[int] = ()
) -> Locked:
    """The only way to open a radio. A planned use takes it from a live one, never the other way round.

    A live user brings the lock, because the parent process holds it too. See airsweeper.live.guard.
    """
    held = live or lock.Planned(radio, inherited=inherited)
    try:
        return Locked(_driver(radio), held)
    except BaseException:
        held.close()
        raise


def describe(radio: Radio, *, inherited: Sequence[int] = (), other: bool = False) -> RadioInfo:
    """Ask a live user, or a recorder on a radio we only need for planning."""
    limit = time.monotonic() + 2
    while True:
        if info := lock.published(radio, recording=other):
            return info
        try:
            opened = open_source(radio, inherited=inherited) if inherited else open_source(radio)
            break
        except lock.Busy:
            # The owner may still be opening the radio or briefly inspecting it for a plan.
            if not other or time.monotonic() >= limit:
                raise
            time.sleep(0.02)
    with closing(opened) as source:
        return source.describe()


def _driver(radio: Radio) -> Source:
    # A requested control is never silently ignored or copied into metadata as applied.
    controls = {
        "antenna",
        "antenna_port",
        "bias_t",
        "ppm",
        "agc",
        "bandwidth_hz",
        "direct_sampling",
        "clock_source",
        "time_source",
    }
    requested = {key for key in controls if getattr(radio, key) is not None}
    try:
        check_power(radio)
    except ConfigError as error:
        raise SourceError(str(error)) from None
    if radio.driver == "sdrplay" or radio.soapy_driver == "hackrf":
        requested.discard("bias_t")
    if radio.gains:
        requested.add("gains")
    soapy_controls = (controls - {"direct_sampling", "bias_t"}) | {"gains"}
    supported = {
        "airspy": {"bias_t"},
        "rtlsdr": {"direct_sampling", "ppm", "bias_t"},
        "soapy": soapy_controls,
        "sdrplay": soapy_controls,
    }
    if missing := requested - supported.get(radio.driver, set()):
        raise SourceError(f"unsupported radio settings: {', '.join(sorted(missing))}")
    if radio.driver in {"airspyhf", "hydrasdr"}:
        from airsweeper.sources.native import Native

        return Native(radio)
    if radio.driver == "ka9q":
        from airsweeper.sources.ka9q import Ka9q

        return Ka9q(radio)
    if radio.driver == "airspy":
        from airsweeper.sources.airspy import Airspy

        return Airspy(radio.serial, bias_t=radio.bias_t)
    if radio.driver == "rtlsdr":
        from airsweeper.sources.rtlsdr import RtlSdr

        return RtlSdr(
            radio.serial, direct_sampling=radio.direct_sampling, ppm=radio.ppm, bias_t=radio.bias_t
        )
    if radio.driver == "sdrplay":
        from airsweeper.sources.sdrplay import SDRplay

        return SDRplay(radio)
    if radio.driver == "soapy":
        from airsweeper.sources.soapy import Soapy

        return Soapy(
            radio.serial,
            soapy_driver=radio.soapy_driver,
            channel=radio.channel,
            allowed_drivers=radio.allowed_drivers,
            device_args=radio.device_args,
            stream_args=radio.stream_args,
            settings=radio,
        )
    if radio.driver == "synthetic":
        from airsweeper.sources.synthetic import Synthetic

        return Synthetic()
    raise SourceError(f"unknown driver {radio.driver!r}; there is: {', '.join(DRIVERS)}")


def discover(problems: list[str] | None = None) -> list[Radio]:
    """Every radio that is plugged in, with labels that say nothing about its serial number."""
    from airsweeper.sources import airspy, rtlsdr, soapy

    devices = [("airspy", airspy.serials()), ("rtlsdr", rtlsdr.serials())]
    try:
        devices.append(("soapy", soapy.serials()))
    except SourceError as error:
        # An optional module must not stop the native drivers. Doctor reports why it is absent.
        if problems is not None:
            problems.append(str(error))
    found = []
    for driver, serials in devices:
        for index, serial in enumerate(serials, 1):
            label = driver if len(serials) == 1 else f"{driver}-{index}"
            found.append(Radio(label, driver, serial))
    try:
        hacks = soapy.devices(soapy_driver="hackrf", allowed_drivers=("hackrf",))
        for index, item in enumerate(hacks, 1):
            if not item.get("serial"):
                raise SourceError("SoapySDR cannot identify the HackRF")
            label = "hackrf" if len(hacks) == 1 else f"hackrf-{index}"
            found.append(
                Radio(
                    label,
                    "soapy",
                    item["serial"],
                    soapy_driver="hackrf",
                    allowed_drivers=("hackrf",),
                )
            )
    except SourceError as error:
        if problems is not None and str(error) not in problems:
            problems.append(str(error))
    # The image starts its local vendor service only after explicit licence acceptance.
    if os.environ.get("AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE") == "1":
        from airsweeper.sources.sdrplay import SDRplay

        try:
            plays = SDRplay.discover()
            if not plays and problems is not None:
                problems.append("no SDRplay device; check the module, service and USB access")
            found.extend(plays)
        except SourceError as error:
            if problems is not None:
                problems.append(str(error))
    return found


def radios(config: Config, problems: list[str] | None = None) -> list[Radio]:
    return list(config.radios) or discover(problems)


def share(everyone: Sequence[tuple[Radio, RadioInfo]]) -> None:
    """Leave what every radio can do to the processes that this one starts."""
    os.environ[FOUND] = json.dumps([[asdict(radio), asdict(info)] for radio, info in everyone])


def shared() -> list[tuple[Radio, RadioInfo]]:
    found = []
    for radio, info in json.loads(os.environ.get(FOUND, "[]")):
        found.append((Radio(**radio), RadioInfo.from_dict(info)))
    return found

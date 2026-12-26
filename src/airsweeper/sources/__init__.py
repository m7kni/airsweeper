"""Radios and other places that samples come from."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import asdict

from airsweeper.config import Config, Radio
from airsweeper.sources.base import RadioInfo, Source, SourceError

DRIVERS = ("airspy", "rtlsdr", "soapy", "synthetic")
# "run" tells its recorders what it found, because a radio that one of them holds cannot be asked again
FOUND = "AIRSWEEPER_FOUND"


def open_source(radio: Radio) -> Source:
    if radio.driver == "airspy":
        from airsweeper.sources.airspy import Airspy

        return Airspy(radio.serial)
    if radio.driver == "rtlsdr":
        from airsweeper.sources.rtlsdr import RtlSdr

        return RtlSdr(radio.serial)
    if radio.driver == "soapy":
        from airsweeper.sources.soapy import Soapy

        return Soapy(radio.serial)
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
    return found


def radios(config: Config, problems: list[str] | None = None) -> list[Radio]:
    return list(config.radios) or discover(problems)


def share(everyone: Sequence[tuple[Radio, RadioInfo]]) -> None:
    """Leave what every radio can do to the processes that this one starts."""
    os.environ[FOUND] = json.dumps([[asdict(radio), asdict(info)] for radio, info in everyone])


def shared() -> list[tuple[Radio, RadioInfo]]:
    found = []
    for radio, info in json.loads(os.environ.get(FOUND, "[]")):
        info |= {"rates": tuple(info["rates"]), "gains": tuple(info["gains"])}
        found.append((Radio(**radio), RadioInfo(**info)))
    return found

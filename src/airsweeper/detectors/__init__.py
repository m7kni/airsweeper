"""Detectors. Every module here may list detectors in a tuple named DETECTORS."""

from __future__ import annotations

import importlib
import pkgutil
from functools import cache

from airsweeper.decoder_programs import find
from airsweeper.detectors.base import Detector


@cache
def detectors() -> tuple[Detector, ...]:
    found: dict[str, Detector] = {}
    for module in pkgutil.iter_modules(__path__, f"{__name__}."):
        for detector in getattr(importlib.import_module(module.name), "DETECTORS", ()):
            if detector.name in found:
                raise ValueError(f"two detectors are called {detector.name}")
            found[detector.name] = detector
    return tuple(found.values())


def detectors_by_type() -> dict[str, list[str]]:
    """Return the names of all detectors declaring each type, including slice detectors."""
    out: dict[str, list[str]] = {}
    for detector in detectors():
        for type_id in detector.types:
            out.setdefault(type_id, []).append(detector.name)
    return out


def missing_programs(detector: Detector) -> list[str]:
    return [program for program in detector.needs if find(program) is None]

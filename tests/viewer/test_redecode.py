"""A second reading of a generated clip. No recordings or external decoders."""

from __future__ import annotations

import asyncio
from importlib.util import find_spec

import numpy as np

from airsweeper.synth import paging


def samples() -> bytes:
    iq = paging.adjacent_pages()
    both = np.pad(iq, (0, 2 * paging.RATE - len(iq)))
    return np.rint(both.view("f4") * 16384).astype("<i2").tobytes()


def test_second_reading_of_generated_clip() -> None:
    assert find_spec("airsweeper.viewer.redecode"), "No isolated clip decoder"
    from airsweeper.viewer import redecode

    spec = {"start_ms": 0, "end_ms": 2000, "offset_hz": 0, "mode": "normal", "decoder": "pocsag"}
    good = asyncio.run(redecode.decode(samples(), spec))
    assert good["text"] == paging.TEXT
    assert good["checked"] == "passed"
    assert good["rate"] == 1200
    assert good["checked_words"] == 16
    assert good["version"] > 0
    for change in ({"decoder": "flex"}, {"start_ms": 1000}):
        bad = asyncio.run(redecode.decode(samples(), spec | change))
        assert bad["checked"] == "no match"
        assert "text" not in bad

"""Sharing a candidate must cost one window selection and give independent evidence."""

from __future__ import annotations

import gc
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from weakref import ref

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.dmr_short_lc import ShortLink
from airsweeper.detectors.fourfsk import Bank, DigitalVoice
from airsweeper.detectors.trunking import Trunking
from airsweeper.model import Candidate, Evidence, Span
from airsweeper.synth.dmr_short_lc import without_sync
from airsweeper.synth.fourfsk import make_dmr_base
from airsweeper.synth.trunking import make_p25_control


@pytest.mark.parametrize("make", [make_dmr_base, make_p25_control, without_sync])
def test_one_window_per_channel(make) -> None:
    iq = make(np.random.default_rng(1), 1)
    spans = (Span(0, 1),)
    candidate = Candidate(0, -6250, 6250, 0, 18, 20, 1, spans)
    context = Context(0, 48_000, 1)
    detectors = (DigitalVoice(), Trunking(), ShortLink())

    def channel() -> Channel:
        return Channel(candidate, 48_000, iq.copy(), spans, 0.01)

    def read(
        detector: DigitalVoice | Trunking | ShortLink, subject: Channel
    ) -> tuple[Evidence, ...]:
        return tuple(detector.examine(subject, context))

    separate = [read(detector, channel()) for detector in detectors]
    assert any(separate)
    for _ in range(2):
        shared = channel()
        samples = ref(shared.iq)
        with patch.object(Bank, "_busiest", wraps=Bank._busiest) as select:
            with ThreadPoolExecutor(max_workers=3) as pool:
                results = [pool.submit(read, detector, shared) for detector in detectors]
                assert [r.result() for r in results] == separate
            assert select.call_count == 1
        del shared, select
        gc.collect()
        assert samples() is None

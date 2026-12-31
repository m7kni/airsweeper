"""Look for a checked burst even when its tones are separate survey peaks."""

from collections.abc import Iterator, Mapping
from typing import Literal

from airsweeper import fsk_checks
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.detectors.srd import SplitShortRange
from airsweeper.model import Candidate, Certainty, Evidence, Fact

MODE = "fsk-24100"
_SPLIT = SplitShortRange()


class Fsk24100:
    name = MODE
    version = 2
    types = (MODE,)
    scope: Literal["slice"] = "slice"
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "symbol_rate": Fact("Bd", 24100, 24100),
        "frame_bits": Fact("bit", 128, 128),
        "sync": Fact(words=frozenset({fsk_checks.SYNC})),
        "check": Fact(words=frozenset({"sum8+crc16-cms"})),
    }

    def wants(self, candidate: Candidate) -> bool:
        return _SPLIT.wants(candidate) and candidate.longest_s >= 0.005

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        if context.rate_hz < 96000:
            return
        targets = [c for c in subject.candidates if c.width_hz >= 50000]
        targets.extend(
            c
            for c, _, _ in SplitShortRange._joined(subject.candidates)
            if 50000 <= c.width_hz <= 120000
        )
        found: list[int] = []
        for c in sorted(targets, key=lambda c: -c.snr_db)[:12]:
            if any(abs(c.centre_hz - hz) < 20000 for hz in found):
                continue
            for span in sorted(c.spans, key=lambda s: -s.seconds)[:4]:
                start = max(0, span.start - 0.005)
                rate = min(context.rate_hz, 200000)
                iq = subject.tune(c.centre_hz, 100000, start, min(span.seconds, 0.04) + 0.01, rate)
                hit = next(fsk_checks.frames(iq, rate, MODE), None)
                if hit:
                    _, frame = hit
                    yield Evidence(
                        MODE,
                        Certainty.DECODED,
                        0.95,
                        {
                            "symbol_rate": fsk_checks.BAUD,
                            "frame_bits": frame.size_bits,
                            "sync": frame.sync,
                            "check": frame.check,
                        },
                        content=(frame.body,),
                        candidate=c,
                        covers=(c.low_hz, c.high_hz),
                    )
                    found.append(c.centre_hz)
                    break


DETECTORS = (Fsk24100(),)

"""Exercise the two live outputs and triggered IQ from one invented burst source."""

from pathlib import Path
from typing import Any

import numpy as np
import pytest

from airsweeper.config import Radio
from airsweeper.live import waterfall
from airsweeper.sources import Locked, lock
from airsweeper.sources.synthetic import Synthetic
from airsweeper.sources.synthetic_session import SyntheticStream
from tests.live.test_continuous import Observed


def test_two_outputs_share_the_continuous_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    carrier = 100_000_000
    radio = Radio("invented", "synthetic", rate_hz=256_000)
    held = lock.Live(radio)
    source = SyntheticStream(carrier, 16_000, test_burst=True)
    driver = Locked(Synthetic(source), held)
    rows: list[waterfall.WaterfallFrame] = []
    pcm = [bytearray(), bytearray()]

    class Listener(Observed):
        def say(self, kind: str, data: bytes = b"", **more: Any) -> None:
            if kind == "spectrum":
                rows.append(waterfall.decode_frame(data))
            elif kind in ("sound", "second"):
                assert more["rate_hz"] == 16_000
                pcm[more["slot"]].extend(data)
            super().say(kind, data, **more)

    session = Listener(radio, driver, held)
    try:
        facts = session.tune({"slot": 0, "hz": carrier, "mode": "nfm"})
        stream = session.stream
        assert stream is not None
        session.tune({"slot": 1, "hz": carrier + 500, "mode": "am"})
        for _ in range(200):
            session._turn()
            if len(rows) >= 2:
                break
        assert len(rows) == 2
        session.record(
            {
                "centre_hz": facts["centre_hz"],
                "id": "clip",
                "seconds": 1,
                "stem": str(tmp_path / "clip"),
                "part_bytes": 4 * 256_000,
            }
        )
        for _ in range(200):
            session._turn()
            if len(rows) >= 4:
                break
        session.stop({"id": "clip", "why": "requested"})
        assert session.stream is stream
        assert [r.sequence for r in rows] == [0, 1, 2, 3]
        assert all(max(r.peak) > max(r.mean) for r in rows)
        assert any(pcm[0]) and any(pcm[1]) and pcm[0] != pcm[1]
        assert len(pcm[0]) == len(pcm[1]) == 12 * 640
        iq = np.fromfile(tmp_path / "clip.0.live", "<i2").reshape(4, 16000, 2)
        assert not iq[:, :4000].any() and not iq[:, 8000:].any()
        assert np.all(np.any(iq[:, 4000:8000], axis=(1, 2)))
    finally:
        session._quiet()
        driver.close()

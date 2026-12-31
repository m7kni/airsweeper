"""Run the live holder with invented replies instead of a vendor process."""

import time
from dataclasses import asdict
from typing import Any, cast
from unittest.mock import patch

from airsweeper.live import radio
from airsweeper.sources import RadioInfo
from airsweeper.sources.sdrplay import SDRplay


class Receiver(SDRplay):
    first = 0
    discard = 0

    def _launch(self) -> None:
        self.child = cast(Any, object())  # session identity, not a process

    def close(self) -> None:
        self.child = None

    def request(self, command: str, **fields: Any) -> tuple[dict[str, Any], bytes]:
        if command == "describe":
            info = RadioInfo(
                "sdrplay",
                1_000_000,
                200_000_000,
                (2_000_000,),
                0.8,
                (),
                "ci16_le",
                rsp_model="" if self.radio.label == "unknown" else "RSPduo",
                rsp_hiz=False,
            )
            return asdict(info), b""
        if command == "start":
            self.first = 0
            self.discard = 0
            return {"reductions": fields["reductions"]}, b""
        if command == "set_reductions":
            self.discard = 100_000
            # Distinguish an applied value from a form echo and a restarted stream.
            actual = fields["reductions"]
            if actual["ifgr"] == 28:
                actual = actual | {"ifgr": 29}
            return {"reductions": actual}, b""
        if command == "next":
            time.sleep(0.01)
            self.first += self.discard
            header = {"first": self.first, "discarded": self.discard}
            self.discard = 0
            self.first += 20_000
            return header, bytes(20_000 * 8)
        assert command in ("open", "stop")
        return {}, b""


if __name__ == "__main__":
    with patch("airsweeper.sources.sdrplay.SDRplay", Receiver):
        radio.main()

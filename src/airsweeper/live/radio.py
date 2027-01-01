"""The process that holds one radio for live use. The service starts one, below a guard, for each radio in use.

It is a process of its own so that a driver that hangs can be stopped, which gives the radio back. It reads commands
as JSON lines, and answers with JSON lines that may have bytes behind them. It ends when a plan wants the radio, when
the service goes away, when the radio stops giving samples, and when it is told to.
"""

from __future__ import annotations

import fcntl
import json
import os
import select
import signal
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from airsweeper.config import Radio
from airsweeper.live import dsp, guard, vfo, waterfall
from airsweeper.live.continuous import Continuous
from airsweeper.plan import BYTES, reach
from airsweeper.reductions import GAIN_ERROR, Reductions, configured, rf_steps
from airsweeper.sources import Locked, SourceError, lock, open_source
from airsweeper.sources.base import Capture
from airsweeper.sources.session import SessionConfig

LISTEN_S = 600.0  # rtl_sdr can only count so far, so listening goes on in pieces
STALL_S = 10.0  # without samples: the radio was unplugged, or its driver hangs
STOP_S = 6.0  # for a driver to stop. A plan does not wait this long: it stops the whole process
ROWS_PER_SECOND = 16
CHUNK = 1 << 20
AHEAD_S = 0.5  # an invented radio can be faster than time
BEHIND_S = 0.5  # then sound and spectrum are skipped, because the recording matters more
PLANNED = "a planned recording needs the radio"


class Refusal(Exception):
    pass


class Stream:
    """One capture, read from a pipe while the driver writes it as if it were a file."""

    def __init__(self, source: Locked, tuning: dict[str, Any], seconds: float) -> None:
        self.result: Capture | None = None
        self.problem = ""
        self.bytes = 0
        self.first = 0.0  # when the samples began to arrive
        self._seen = time.monotonic()
        self._began = 0.0
        # Only file-only sources use this adapter. Holding the write descriptor
        # removes the race between a delayed open and a reader closing.
        self.handle, writer = os.pipe()
        os.set_blocking(self.handle, False)
        path = Path(f"/dev/fd/{writer}")
        if hasattr(fcntl, "F_SETPIPE_SZ"):
            with suppress(OSError):
                fcntl.fcntl(self.handle, fcntl.F_SETPIPE_SZ, CHUNK)

        def work() -> None:
            try:
                self.result = source.capture(
                    tuning["centre_hz"], tuning["rate_hz"], seconds, tuning["gain"], path
                )
            except (SourceError, OSError, ValueError) as error:
                self.problem = str(error) or type(error).__name__
            finally:
                os.close(writer)

        self._thread = threading.Thread(target=work, daemon=True)
        self._thread.start()

    def read(self) -> bytes:
        try:
            data = os.read(self.handle, CHUNK)
        except BlockingIOError:
            return b""
        if data:
            self._seen = time.monotonic()
            if not self.first:
                self.first, self._began = time.time(), self._seen
            self.bytes += len(data)
        return data

    def ended(self) -> bool:
        return not self._thread.is_alive()

    def stalled(self, timeout: float) -> bool:
        return time.monotonic() - self._seen > timeout

    def ahead(self, bytes_a_second: float) -> float:
        """Seconds of samples beyond what the clock allows; below zero when reading is late."""
        if not self.first:
            return 0.0
        return self.bytes / bytes_a_second - (time.monotonic() - self._began)

    def close(self, timeout: float) -> bool:
        """Stop the driver, which finds its file closed. False when it does not stop."""
        os.close(self.handle)
        self._thread.join(timeout)
        return self.ended()


class Files:
    """The samples of one recording, in parts as long as those of a planned recording."""

    def __init__(self, order: dict[str, Any]) -> None:
        self.id: str = order["id"]
        self.seconds: float = order["seconds"]
        self.bytes = 0
        self.told = False
        self._stem = order["stem"]
        self._part_bytes: int = order["part_bytes"]
        self._out: BinaryIO | None = None
        self.pending: deque[bytes] = deque()
        self.remaining = 0

    def append(self, data: bytes) -> bool:
        # Drain history incrementally so starting a clip never waits for the
        # entire ring to reach disk. The backlog only shrinks after triggering.
        self.pending.append(data[: self.remaining])
        self.remaining -= len(self.pending[-1])
        budget = 2 * len(data)
        while self.pending and (budget > 0 or not self.remaining):
            block = self.pending.popleft()
            self.write(block)
            budget -= len(block)
        return not self.remaining

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            left = self._part_bytes - self.bytes % self._part_bytes
            if self._out is None:
                number = self.bytes // self._part_bytes
                path = Path(f"{self._stem}.{number}.live")
                self._out = path.open("xb", buffering=0)
            done = self._out.write(view[:left])
            self.bytes += done
            view = view[done:]
            if done == left:
                self.close()

    def close(self) -> None:
        if self._out is not None:
            self._out.close()
            self._out = None


class Session:
    def __init__(self, radio: Radio, source: Locked, held: lock.Live) -> None:
        self.radio, self.source, self.held = radio, source, held
        self.info = source.describe()
        held.publish(self.info)
        self.unit = BYTES[self.info.format]
        self.tuning: dict[str, Any] = {}
        self._power: dict[str, object] = {}
        self.reductions: Reductions | None = None
        self.stream: Stream | Continuous | None = None
        self.files: Files | None = None
        self.sound: dsp.Sound | None = None
        self.bank: vfo.Bank | None = None
        self.second: dict[str, Any] | None = None
        self.next_meter = 0.0
        self.overload_until = 0.0
        self.rest = b""
        self.spectrum: dsp.Spectrum
        self.sequence = 0
        self.typed = b""
        self.why = ""  # set when it is time to go

    def say(self, kind: str, data: bytes = b"", **more: Any) -> None:
        # In one piece per message, and complete: the service counts on it.
        out = memoryview(
            json.dumps({"kind": kind, "bytes": len(data), **more}).encode() + b"\n" + data
        )
        while out:
            out = out[os.write(1, out) :]

    # what the service can ask for

    def tune(self, order: dict[str, Any]) -> dict[str, Any]:
        """Listen at a frequency. Only moving inside what is already received leaves a recording alone."""
        hz, mode = order["hz"], order["mode"]
        slot = order.get("slot")
        widths = vfo.WIDTHS if slot is not None else dsp.WIDTHS
        if mode not in widths:
            raise Refusal(f"mode must be one of {', '.join(widths)}")
        low, high = reach(self.radio, self.info)
        if self.radio.driver == "airspyhf":
            if hz <= 31_000_000:
                high = min(high, 31_000_000)
            else:
                low = max(low, 60_000_000)
        if not low <= hz <= high:
            raise Refusal(f"this radio covers {low / 1e6:g} to {high / 1e6:g} MHz")
        # A smaller rate than the best is kinder to the computer and the disk.
        rate = self.radio.rate_hz or min(self.info.rates)
        choice = self._reductions(order)
        gain = None if choice else self._gain(order.get("gain"))
        now = self.tuning
        width = order.get("width_hz") or widths[mode]
        if mode == "wfm" and width != widths[mode]:
            raise Refusal("WFM uses a fixed bandwidth")
        if mode != "wfm" and not 500 <= width <= (6000 if mode in ("lsb", "usb", "cw") else 20000):
            raise Refusal("invalid passband width")
        usable = self.info.usable_hz(rate)
        room = usable / 2 - (width if mode in ("lsb", "usb") else width / 2)
        if room <= 0:
            raise Refusal("the rate of this radio is too low to listen")
        inside = bool(now) and abs(hz - now["centre_hz"]) <= room and gain == now["gain"]
        changing = choice != self.reductions
        if self.files and (not inside or changing):
            raise Refusal(
                f"recording {self.files.id} is running on this radio, and this would spoil it"
            )
        channel = {
            "hz": hz,
            "mode": mode,
            "width_hz": width,
            "squelch_dbfs": order.get("squelch_dbfs", -160),
        }
        if slot == 1:
            if not inside or changing or not self.bank:
                raise Refusal("tune VFO 1 first and choose a channel inside its band")
            try:
                self.bank.tune(1, **channel)
            except ValueError as error:
                raise Refusal(str(error)) from error
            self.second = channel
            self._bank_tuned()
            return self._facts()
        if self.second and (not inside or changing):
            raise Refusal("remove VFO 2 before changing the radio band or gain")
        target: dict[str, Any]
        if inside:
            target = now | channel
        else:
            # beside the centre, where the radio has a spike of its own
            centre = round(hz + room / 4)
            centre = centre if centre <= high else round(hz - room / 4)
            if self.radio.driver == "ka9q":
                centre = self.radio.ka9q_centre_hz
                if abs(hz - centre) > room:
                    raise Refusal("outside the fixed ka9q channel")
            target = {
                **channel,
                "centre_hz": centre,
                "rate_hz": rate,
                "gain": gain,
            }
        if choice:
            try:
                steps = rf_steps(self.info.rsp_model, target["centre_hz"], hiz=self.info.rsp_hiz)
            except ValueError as error:
                raise Refusal(str(error)) from error
            if choice.rfgr not in steps:
                raise Refusal("this RF step is unavailable at this centre frequency. Try RF step 0")
            target["rf_steps"] = [{"step": step, "db": db} for step, db in steps.items()]
        if slot is not None or self.bank:
            try:
                bank = (
                    self.bank
                    if inside and self.bank
                    else vfo.Bank(target["centre_hz"], rate, round(usable))
                )
                bank.tune(0, **channel)
            except ValueError as error:
                raise Refusal(str(error)) from error
            self.bank = bank
        self.tuning = target
        self.reductions = choice
        self._listen(restart=not inside, adjust=inside and changing)
        return self._facts()

    def remove_second(self, _order: dict[str, Any]) -> dict[str, Any]:
        if not self.bank:
            raise Refusal("no VFO is running")
        self.bank.remove(1)
        self.second = None
        self._bank_tuned()
        return self._facts()

    def _reductions(self, order: dict[str, Any]) -> Reductions | None:
        if self.radio.driver != "sdrplay":
            return None
        if order.get("gain") is not None or self.radio.gain != "auto":
            raise Refusal(GAIN_ERROR)
        stages = {name: order[name] for name in ("rfgr", "ifgr") if name in order}
        if not stages and self.reductions:
            return self.reductions
        try:
            return configured(stages or self.radio.gains, agc=bool(self.radio.agc))
        except ValueError as error:
            raise Refusal(str(error)) from error

    def _gain(self, wanted: float | None) -> float:
        gains = self.info.gains
        if wanted is None:
            if self.tuning:
                return self.tuning["gain"]
            wanted = self.radio.gain if isinstance(self.radio.gain, int | float) else None
        if wanted is None:
            return gains[len(gains) // 2]
        return min(gains, key=lambda gain: abs(gain - wanted))

    def _facts(self) -> dict[str, Any]:
        usable = round(self.info.usable_hz(self.tuning["rate_hz"]))
        facts = self.tuning | {
            "usable_hz": usable,
            "format": self.info.format,
            "full_scale": self.info.full_scale,
            "second": self.second,
            "vfo": bool(self.bank),
        }
        facts.update(self._power)
        if self.radio.driver == "airspy" and self.radio.bias_t is False:
            facts["bias_t"] = False
        return facts

    def record(self, order: dict[str, Any]) -> dict[str, Any]:
        if self.files:
            raise Refusal(f"recording {self.files.id} is running on this radio already")
        if not self.tuning:
            raise Refusal("tune the radio first")
        if order["centre_hz"] != self.tuning["centre_hz"]:
            raise Refusal("the radio was tuned again meanwhile")
        self.files = Files(order)
        if isinstance(self.stream, Continuous):
            samples = round(self.files.seconds * self.tuning["rate_hz"])
            # Keep the requested duration and disk reservation. At least half
            # of even a short recording is new input after the click.
            history = min(self.stream.held, samples // 2 * self.unit)
            self.files.pending.extend(self.stream.history(history))
            self.files.remaining = samples * self.unit - history
            if history:
                self.files.told = True
                began = self.stream.first + (self.stream.bytes - history) / (
                    self.unit * self.tuning["rate_hz"]
                )
                self.say(
                    "began", id=self.files.id, start=datetime.fromtimestamp(began, UTC).isoformat()
                )
        else:
            self._listen(restart=True)
        return self._facts()

    def stop(self, order: dict[str, Any]) -> dict[str, Any]:
        if not self.files or self.files.id != order["id"]:
            raise Refusal("that recording is not running")
        self._recorded(order["why"])
        if not isinstance(self.stream, Continuous):
            self._listen(restart=True)
        return {}

    def close(self, order: dict[str, Any]) -> dict[str, Any]:
        self.why = str(order.get("why", "")) or "closed"
        return {}

    # samples

    def _applied(self, config: SessionConfig) -> None:
        self._power = config.power_facts()
        if self.reductions is None:
            self.tuning["gain"] = config.gain
            return
        if config.reductions is None:
            raise SourceError("SDRplay did not confirm gain reductions")
        self.reductions = config.reductions
        self.tuning.update(asdict(config.reductions))

    def _listen(self, *, restart: bool, adjust: bool = False) -> None:
        if adjust:
            assert isinstance(self.stream, Continuous) and self.reductions is not None
            self._applied(self.stream.adjust(self.reductions, STALL_S))
            self.rest = b""
        elif restart:
            self._quiet()
            if self.source.streaming:
                config = SessionConfig(
                    self.tuning["centre_hz"],
                    self.tuning["rate_hz"],
                    0 if self.reductions else self.tuning["gain"],
                    self.reductions,
                )
                self.stream = Continuous(self.source, config, self.info, self.radio)
                self._applied(self.stream.tuning(STALL_S))
            else:
                seconds = self.files.seconds if self.files else LISTEN_S
                self.stream = Stream(self.source, self.tuning, seconds)
            self.rest = b""
        if restart or adjust or (self.bank and self.sound):
            # Legacy clients still see 200 ms rows. Slot tuning opts into faster rows.
            rows_per_second = ROWS_PER_SECOND if self.bank else 5
            self.spectrum = dsp.Spectrum(round(self.tuning["rate_hz"] / rows_per_second))
            self.sound = None
        rate = self.tuning["rate_hz"]
        if self.bank:
            if restart or adjust:
                self._reset_bank()
            self._bank_tuned()
            return
        self.sound = dsp.Sound(
            rate,
            self.tuning["hz"] - self.tuning["centre_hz"],
            self.tuning["mode"],
            self.tuning["width_hz"],
        )
        self.say("tuned", sound_hz=self.sound.rate_hz, **self._facts())

    def _bank_tuned(self) -> None:
        rate = dsp.WFM_SOUND_HZ if self.tuning["mode"] == "wfm" else dsp.SOUND_HZ
        self.say("tuned", sound_hz=rate, **self._facts())

    def _reset_bank(self) -> None:
        rate = self.tuning["rate_hz"]
        self.bank = vfo.Bank(self.tuning["centre_hz"], rate, round(self.info.usable_hz(rate)))
        self.bank.tune(
            0, **{name: self.tuning[name] for name in ("hz", "mode", "squelch_dbfs", "width_hz")}
        )
        if self.second:
            self.bank.tune(1, **self.second)

    def _quiet(self) -> None:
        stream, self.stream = self.stream, None
        if stream and not stream.close(STOP_S):
            self._recorded("the radio's driver hangs")
            self.say("gone", why="the radio's driver hangs", planned=False)
            os._exit(1)

    def _recorded(self, why: str, got: Capture | None = None) -> None:
        files, self.files = self.files, None
        if not files:
            return
        try:
            while files.pending:
                files.write(files.pending.popleft())
        except OSError as error:
            why = f"the disk refused the samples: {error.strerror}"
        finally:
            files.close()
        self.say(
            "recorded",
            id=files.id,
            why=why,
            start=got.start.isoformat() if got else None,
            dropped=got.dropped if got else None,
            gaps=got.gaps if got else (),
        )

    def _samples(self, data: bytes) -> None:
        assert self.stream
        if self.files:
            if not self.files.told:
                self.files.told = True
                began = self.stream.first - len(data) / (self.unit * self.tuning["rate_hz"])
                if isinstance(self.stream, Continuous):
                    began = self.stream.first + (self.stream.bytes - len(data)) / (
                        self.unit * self.tuning["rate_hz"]
                    )
                start = datetime.fromtimestamp(began, UTC).isoformat()
                self.say("began", id=self.files.id, start=start)
            try:
                if isinstance(self.stream, Continuous):
                    if self.files.append(data):
                        self._recorded("")
                else:
                    self.files.write(data)
            except OSError as error:
                if self.files:
                    self.files.pending.clear()
                self._recorded(f"the disk refused the samples: {error.strerror}")
                if not isinstance(self.stream, Continuous):
                    self._listen(restart=True)
                return
        if self.stream.ahead(self.unit * self.tuning["rate_hz"]) < -BEHIND_S:
            self.rest = b""
            self.spectrum.reset()
            if self.bank and self.next_meter:
                self.next_meter = 0
                self._reset_bank()
            whole = self.stream.bytes % self.unit
            self.rest = data[len(data) - whole :] if whole else b""
            return
        data = self.rest + data
        whole = len(data) // self.unit * self.unit
        self.rest = data[whole:]
        iq = dsp.samples(data[:whole], self.info.format, self.info.full_scale)
        if self.bank:
            if iq.size and (abs(iq.real).max() >= 0.99 or abs(iq.imag).max() >= 0.99):
                self.overload_until = time.monotonic() + 3
            for frames in self.bank.feed(iq):
                for slot, frame in frames.items():
                    if frame.pcm:
                        self.say(
                            "second" if slot else "sound",
                            frame.pcm,
                            slot=slot,
                            rate_hz=frame.rate_hz,
                            channels=frame.channels,
                        )
                now = time.monotonic()
                if now >= self.next_meter:
                    self.next_meter = now + 0.2
                    self.say(
                        "meters",
                        overload=now < self.overload_until,
                        levels=[
                            {"dbfs": round(f.dbfs, 1), "squelched": f.squelched}
                            for f in frames.values()
                        ],
                    )
        elif self.sound and (sound := self.sound.feed(iq)):
            self.say("sound", sound, slot=0, rate_hz=self.sound.rate_hz)
        for peak, mean in self.spectrum.feed(iq):
            self._row(peak, mean)

    def _row(self, peak: list[int], mean: list[int]) -> None:
        rate = self.tuning["rate_hz"]
        centre = self.tuning["centre_hz"]
        wire = waterfall.encode_frame(
            sequence=self.sequence, centre_hz=centre, rate_hz=rate, peak_db=peak, mean_db=mean
        )
        self.say(
            "spectrum",
            wire,
            low_hz=centre - rate // 2,
            high_hz=centre + rate // 2,
            db=peak,
            mean=mean,
            sequence=self.sequence,
        )
        self.sequence = (self.sequence + 1) % (1 << 32)

    def _turn(self) -> None:
        """Take what the radio has, for a moment."""
        stream = self.stream
        if stream is None:
            self._commands(0.05)
            return
        a_second = self.unit * self.tuning["rate_hz"]
        if stream.ahead(a_second) > AHEAD_S:
            self._commands(0.02)
            return
        ended = stream.ended()  # looked at before reading, so that nothing is left behind
        if data := stream.read():
            if isinstance(stream, Continuous):
                stream.remember(data)
            self._samples(data)
            self._commands(0)
        elif ended:
            self._finished(stream)
        elif stream.stalled(STALL_S):
            self.why = "the radio stopped giving samples"
        else:
            self._commands(0.005)

    def _finished(self, stream: Stream | Continuous) -> None:
        if stream.problem:
            self.why = stream.problem
            return
        if self.spectrum.pending:
            self._row(*self.spectrum.finish())
        if stream.result and stream.result.dropped is not None:
            self.say("loss", dropped=stream.result.dropped)
        if self.files:
            self._recorded("", stream.result)
        self._listen(restart=True)

    def _commands(self, patience: float) -> None:
        if not select.select([0], [], [], patience)[0]:
            return
        data = os.read(0, 65536)
        if not data:
            self.why = "the live service ended"
            return
        *lines, self.typed = (self.typed + data).split(b"\n")
        for line in lines:
            order = json.loads(line)
            do = {
                "tune": self.tune,
                "remove_second": self.remove_second,
                "record": self.record,
                "stop": self.stop,
                "close": self.close,
            }
            try:
                self.say("reply", to=order["number"], answer=do[order["do"]](order))
            except Refusal as error:
                self.say("reply", to=order["number"], refused=str(error))

    def run(self) -> None:
        looked = 0.0
        while not self.why:
            if time.monotonic() - looked >= 0.05:
                looked = time.monotonic()
                if self.held.wanted():
                    self.why = PLANNED
                    break
            self._turn()
        self._recorded(self.why)
        self.say("gone", why=self.why, planned=self.why == PLANNED)
        self._quiet()
        self.source.close()


def main() -> None:
    # A stop reaches the service, which then says what to do. A signal here would only cut a recording short.
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, signal.SIG_IGN)
    radio, held = guard.given()
    code = 0
    try:
        source = open_source(radio, live=held)
        session = Session(radio, source, held)
        session.say("open", info=asdict(session.info))
        session.run()
    except SourceError as error:
        said = {"kind": "gone", "bytes": 0, "why": str(error), "planned": False}
        os.write(1, json.dumps(said).encode() + b"\n")
        code = 1
    except BrokenPipeError:
        code = 1
    # A driver's thread that hangs must not keep the process. The guard then stops what the driver started.
    os._exit(code)


if __name__ == "__main__":
    main()

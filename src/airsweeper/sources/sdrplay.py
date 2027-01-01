"""Run the entire SDRplay module, including enumeration, in one disposable child.

A private Unix socket carries a length-prefixed JSON header and optional IQ bytes.
Keep the child in the live guard's process group. No module output is forwarded.
A failed operation ends that connection; only a fresh session or capture may retry.
For a long visit the child writes the files and sends a reply as each one is finished.
"""

from __future__ import annotations

import json
import select
import signal
import socket
import subprocess
import sys
import time
import zlib
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np

from airsweeper.config import SDRPLAY_RATE_ERROR, Radio
from airsweeper.reductions import GAIN_ERROR, Reductions, configured
from airsweeper.sources.base import Capture, RadioInfo, SourceError
from airsweeper.sources.session import IQChunk, SessionConfig, SourceSession
from airsweeper.sources.stay import LOOK_S, Stay, Stopped

TIMEOUT = 8.0
MAX_HEADER = 65536
MAX_CHUNK = 65536 * 8
PAIR_ERRORS = {"pair-overflow", "pair-timeout", "pair-failed"}
# Only fixed, public reasons may cross the worker boundary. In particular,
# filesystem errors can contain the full path to a recording.
RX_ERRORS = {
    "SoapySDR could not activate reception": "could not activate reception",
    SDRPLAY_RATE_ERROR: SDRPLAY_RATE_ERROR,
    "above 2 MS/s use one RSPduo tuner": "above 2 MS/s use one RSPduo tuner",
}


def _send(link: socket.socket, header: dict[str, Any], data: bytes = b"") -> None:
    encoded = json.dumps(header | {"bytes": len(data)}).encode()
    if len(encoded) > MAX_HEADER:
        raise SourceError("SDRplay request too large")
    link.sendall(len(encoded).to_bytes(4) + encoded + data)


def _receive(link: socket.socket, deadline: float | None = None) -> tuple[dict[str, Any], bytes]:
    def read(size: int, maximum: int) -> bytes:
        if not 0 <= size <= maximum:
            raise OSError("invalid SDRplay frame")
        buf = bytearray()
        while len(buf) < size:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                link.settimeout(remaining)
            part = link.recv(size - len(buf))
            if not part:
                raise ConnectionError
            buf.extend(part)
        return bytes(buf)

    header = json.loads(read(int.from_bytes(read(4, 4)), MAX_HEADER))
    return header, read(header.pop("bytes"), MAX_CHUNK)


class SDRplay:
    """Only the child touches the SDR. The parent owns the lock and the deadline."""

    def __init__(self, radio: Radio) -> None:
        if radio.gain != "auto":
            raise SourceError(GAIN_ERROR)
        try:
            configured(radio.gains, agc=bool(radio.agc))
        except ValueError as error:
            raise SourceError(str(error)) from None
        self.radio = radio
        self.child: subprocess.Popen[bytes] | None = None
        self._open()

    @property
    def stays(self) -> bool:
        """Antenna power has to prove that it is off again after each file."""
        return not self.radio.bias_t

    @classmethod
    def discover(cls) -> list[Radio]:
        """Enumerate in a bounded child, selecting the single tuner profile once per device."""
        probe = cls.__new__(cls)
        probe.child = None
        probe._launch()
        try:
            header, _ = probe.request("discover")
            found = header["devices"]
            return [
                Radio(
                    "sdrplay" if len(found) == 1 else f"sdrplay-{index}",
                    "sdrplay",
                    serial,
                    soapy_driver="sdrplay",
                    allowed_drivers=("sdrplay",),
                    device_args={"mode": "ST"} if duo else {},
                )
                for index, (serial, duo) in enumerate(found, 1)
            ]
        finally:
            probe._abort()

    def _open(self) -> None:
        if self.child is not None:
            return
        self._launch()
        self.request("open", radio=asdict(self.radio))

    def _launch(self) -> None:
        self.link, peer = socket.socketpair()
        try:
            with peer:
                self.child = subprocess.Popen(
                    [sys.executable, "-m", "airsweeper.sources.sdrplay"],
                    stdin=peer.fileno(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except OSError:
            self.link.close()
            raise SourceError("cannot start SDRplay worker") from None

    def _abort(self) -> None:
        self.link.close()
        child, self.child = self.child, None
        if child is not None:
            # Let an interrupted worker unwind the active stream and switch off.
            child.terminate()
            try:
                child.wait(timeout=1)
                return
            except subprocess.TimeoutExpired:
                child.kill()
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                raise SourceError("SDRplay worker did not exit") from None

    def _reply(self, duration: float, stays: Sequence[Stay]) -> tuple[dict[str, Any], bytes]:
        deadline = time.monotonic() + TIMEOUT + 1.5 * duration
        while stays and not select.select([self.link], [], [], 0.1)[0]:
            if any(stay.stopped for stay in stays):
                raise Stopped("the stay was ended")
            if time.monotonic() > deadline:
                raise TimeoutError
        return _receive(self.link, deadline)

    def request(
        self,
        command: str,
        *,
        duration: float = 0,
        stays: Sequence[Stay] = (),
        plan: bytes = b"",
        **fields: Any,
    ) -> tuple[dict[str, Any], bytes]:
        """Ask for one thing. With stays, duration is for one file and each file has its own reply."""
        if not self.child:
            raise SourceError("SDRplay session ended")
        try:
            self.link.settimeout(TIMEOUT)
            _send(self.link, {"command": command, **fields}, plan)
            header, data = self._reply(duration, stays)
            while stays and "files" in header:
                for stay, result in zip(stays, header["files"], strict=True):
                    stay.relay(self._capture(result))
                header, data = self._reply(duration, stays)
        except KeyboardInterrupt:
            self._abort()
            raise
        except (OSError, ValueError, SourceError) as error:
            self._abort()
            why = "timed out" if isinstance(error, TimeoutError) else "disconnected"
            hint = (
                "; check antenna power support, input and serial"
                if getattr(self, "radio", None) and self.radio.bias_t
                else ""
            )
            raise SourceError(f"SDRplay worker {why} during {command}{hint}") from None
        if "error" in header:
            if command not in {"retune", "set_reductions"}:
                self._abort()
            reason = header["error"]
            if command == "pair" and isinstance(reason, str) and reason in PAIR_ERRORS:
                hint = "; check antenna power" if fields["other"].get("bias_t") else ""
                raise SourceError(f"SDRplay worker refused pair: {reason}{hint}")
            if command in {"capture", "start"} and reason in RX_ERRORS.values():
                raise SourceError(f"SDRplay worker refused {command}: {reason}")
            hint = "; cannot confirm antenna power" if self.radio.bias_t else ""
            raise SourceError(f"SDRplay worker refused {command}{hint}")
        return header, data

    def describe(self) -> RadioInfo:
        self._open()
        info, _ = self.request("describe")
        return RadioInfo.from_dict(info | {"driver": "sdrplay"})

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
        if not isinstance(gain, Reductions) and gain != 0:
            raise SourceError(GAIN_ERROR)
        self._open()
        result, _ = self.request(
            "capture",
            **self._files(seconds, [stay] if stay else []),
            centre_hz=centre_hz,
            rate_hz=rate_hz,
            seconds=seconds,
            gain=0,
            reductions=asdict(gain) if isinstance(gain, Reductions) else None,
            path=str(path),
        )
        return self._capture(result)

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
        self._open()
        header, _ = self.request(
            "pair",
            **self._files(seconds, stays),
            other=asdict(other),
            centres=centres,
            rate_hz=rate_hz,
            seconds=seconds,
            paths=list(map(str, paths)),
        )
        first, second = header["captures"]
        return self._capture(first), self._capture(second)

    @staticmethod
    def _files(seconds: float, stays: Sequence[Stay]) -> dict[str, Any]:
        """What the worker needs to write consecutive files, and how long one reply may take."""
        if not stays:
            return {"duration": seconds}
        first = stays[0]
        lengths = [end - begin for begin, end in pairwise((0, *first.ends))]
        plan = {
            "files": [list(map(str, stay.paths)) for stay in stays],
            "lengths": lengths,
            "unit": first.unit,
        }
        # A day has thousands of paths, which differ little. They are too long for a header.
        return {
            "stays": stays,
            "duration": max(lengths) / first.rate_hz + LOOK_S,
            "plan": zlib.compress(json.dumps(plan).encode()),
        }

    @staticmethod
    def _capture(result: dict[str, Any]) -> Capture:
        result["start"] = datetime.fromisoformat(result["start"])
        result["gaps"] = tuple(tuple(gap) for gap in result["gaps"])
        return Capture(**result)

    def start(self, config: SessionConfig) -> SourceSession:
        if config.gain != 0:
            raise SourceError(GAIN_ERROR)
        self._open()
        fields = asdict(config)
        fields.pop("power")  # Evidence comes from the worker, never from the tuning request.
        reply, _ = self.request("start", **fields)
        # Older replies carry only reductions. They cannot confirm an opt-in.
        power = reply.get("power", "")
        if power not in (("on",) if self.radio.bias_t else ("", "off")):
            self.request("stop")
            raise SourceError("SDRplay could not confirm the requested antenna power setting")
        return _Session(
            self,
            replace(config, reductions=Reductions(**reply["reductions"]), power=power),
        )

    def close(self) -> None:
        if self.child is not None:
            try:
                self.request("close")
                if self.child.wait(timeout=1):
                    raise SourceError("SDRplay worker exited with an error")
            except subprocess.TimeoutExpired:
                raise SourceError("SDRplay worker timed out closing") from None
            finally:
                self._abort()


class _Session(Iterator[IQChunk]):
    def __init__(self, source: SDRplay, config: SessionConfig) -> None:
        self.source, self.config, self.child = source, config, source.child

    def _active(self) -> bool:
        return self.child is not None and self.source.child is self.child

    def __next__(self) -> IQChunk:
        if not self._active():
            raise StopIteration
        header, data = self.source.request("next")
        return IQChunk(
            header["first"],
            self.config,
            np.frombuffer(data, dtype=np.complex64),
            discarded=header["discarded"],
        )

    def retune(self, centre_hz: int) -> None:
        if not self._active():
            raise SourceError("SDRplay session ended")
        reply, _ = self.source.request("retune", centre_hz=centre_hz)
        self.config = replace(
            self.config, centre_hz=centre_hz, reductions=Reductions(**reply["reductions"])
        )

    def set_gain(self, gain: float) -> None:
        raise SourceError(GAIN_ERROR)

    def set_reductions(self, choice: Reductions) -> None:
        if not self._active():
            raise SourceError("SDRplay session ended")
        reply, _ = self.source.request("set_reductions", reductions=asdict(choice))
        self.config = replace(self.config, reductions=Reductions(**reply["reductions"]))

    def stop(self) -> None:
        if self._active():
            self.child = None
            self.source.request("stop")


def set_reductions(stream: SourceSession, choice: Reductions) -> None:
    """Change both reductions between reads, or set a fixed RF step with IF AGC."""
    if not isinstance(stream, _Session):
        raise SourceError("RFGR and IFGR require an SDRplay session")
    stream.set_reductions(choice)


def _wire(capture: Capture) -> dict[str, Any]:
    return asdict(capture) | {"start": capture.start.isoformat()}


def _stay(
    link: socket.socket,
    capture: Callable[..., Sequence[Capture]],
    fields: dict[str, Any],
    data: bytes,
) -> list[Capture]:
    """Run one reception and say when each file, or pair of files, is finished."""
    plan = json.loads(zlib.decompress(data))
    stays = [
        Stay(list(map(Path, paths)), plan["lengths"], fields["rate_hz"], plan["unit"])
        for paths in plan["files"]
    ]
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(capture, **fields, stays=stays)
        try:
            for captures in zip(*(stay.captures(job) for stay in stays), strict=True):
                _send(link, {"files": [_wire(capture) for capture in captures]})
            # Each file has reported its own gaps. Those of a whole day may not fit in one reply.
            return [replace(capture, gaps=()) for capture in job.result()]
        finally:
            for stay in stays:
                stay.stop()


def _serve(link: socket.socket) -> None:
    from airsweeper.sources.soapy import ReceptionTimeoutError, Soapy, StreamOverflowError

    class WorkerDevice(Soapy):
        _isolated = True

        def capture_stay(self, *, stays: list[Stay], **fields: Any) -> list[Capture]:
            return [self.capture(**fields, stay=stays[0])]

    request, _ = _receive(link)
    if request["command"] == "discover":
        from airsweeper.sources.soapy import _discover, _library

        devices = _discover(_library("sdrplay"), {b"driver": b"sdrplay"})
        available = [
            (item[b"serial"].decode(), b"mode" in item)
            for item in devices
            if item.get(b"serial") and item.get(b"mode", b"ST") == b"ST"
        ]
        _send(link, {"devices": available})
        return
    radio = Radio(**request["radio"])
    if radio.soapy_driver not in {"sdrplay", "remote"} or (
        radio.soapy_driver == "remote" and radio.device_args.get("remote:driver") != "sdrplay"
    ):
        raise SourceError("expected an SDRplay device")
    with closing(
        WorkerDevice(
            radio.serial,
            soapy_driver=radio.soapy_driver,
            channel=radio.channel,
            allowed_drivers=radio.allowed_drivers,
            device_args=radio.device_args,
            stream_args=radio.stream_args,
            settings=radio,
        )
    ) as device:
        _send(link, {})
        stream = None
        try:
            while True:
                fields, plan = _receive(link)
                header: dict[str, Any] = {}
                data = b""
                command = fields.pop("command")
                if fields.get("reductions") is not None:
                    fields["reductions"] = Reductions(**fields["reductions"])
                if command == "close":
                    break
                if command == "describe":
                    header = asdict(device.describe())
                elif command == "capture" or (command == "start" and stream is None):
                    try:
                        if command == "capture":
                            fields["path"] = Path(fields["path"])
                            if plan:
                                (capture,) = _stay(link, device.capture_stay, fields, plan)
                            else:
                                capture = device.capture(**fields)
                            header = _wire(capture)
                        else:
                            stream = device.start(SessionConfig(**fields))
                            header = asdict(stream.config)
                    except (SourceError, OSError) as error:
                        header = {"error": RX_ERRORS.get(str(error), "failed")}
                elif command == "pair" and stream is None:
                    fields["other"] = Radio(**fields["other"])
                    try:
                        captures = (
                            _stay(link, device.capture_pair, fields, plan)
                            if plan
                            else device.capture_pair(**fields)
                        )
                    except StreamOverflowError:
                        header = {"error": "pair-overflow"}
                    except ReceptionTimeoutError:
                        header = {"error": "pair-timeout"}
                    except SourceError, OSError:
                        header = {"error": "pair-failed"}
                    else:
                        header = {"captures": [_wire(capture) for capture in captures]}
                elif stream is None:
                    raise SourceError("no active stream")
                elif command == "stop":
                    stream.stop()
                    stream = None
                elif command == "next":
                    chunk = next(stream)
                    header, data = (
                        {"first": chunk.first, "discarded": chunk.discarded},
                        chunk.iq.tobytes(),
                    )
                elif command in {"retune", "set_reductions"}:
                    try:
                        if command == "retune":
                            stream.retune(fields["centre_hz"])
                        else:
                            stream.set_reductions(fields["reductions"])
                    except SourceError:
                        if stream.stopped:
                            raise  # lost readback, not a rejected control
                        header = {"error": True}
                    else:
                        header = asdict(stream.config)
                else:
                    raise SourceError("unexpected command")
                _send(link, header, data)
        finally:
            if stream is not None:
                stream.stop()
    _send(link, {})


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with socket.socket(fileno=0) as link:
        _serve(link)

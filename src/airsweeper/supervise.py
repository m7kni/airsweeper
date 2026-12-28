"""Keeps the parts of airsweeper running: one recorder for each radio, the analysis and the page."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from airsweeper import diagnostics
from airsweeper.sources import lock

LONGEST_WAIT_S = 60.0


@dataclass(slots=True)
class Part:
    name: str
    argv: Sequence[str]
    process: subprocess.Popen[bytes] | None = None
    failures: int = 0
    began: float = 0.0
    again: float = 0.0
    finished: bool = False
    plan: lock.Planned | None = None


@dataclass(slots=True)
class Supervisor:
    parts: list[Part] = field(default_factory=list)
    stopping: bool = False

    def add(self, name: str, *arguments: str, plan: lock.Planned | None = None) -> None:
        self.parts.append(Part(name, [sys.executable, "-m", "airsweeper", *arguments], plan=plan))

    def _stop(self, *_: object) -> None:
        self.stopping = True

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)
        try:
            while not self.stopping:
                for part in self.parts:
                    self._look(part)
                time.sleep(0.2)
        finally:
            self._end()
        return 0

    def _look(self, part: Part) -> None:
        now = time.monotonic()
        if part.finished:
            return
        if part.process is None:
            if now >= part.again:
                part.began = now
                env = os.environ | diagnostics.child_env(diagnostics.token())
                if part.plan:
                    env[lock.INHERITED] = ",".join(map(str, part.plan.guards))
                part.process = subprocess.Popen(
                    part.argv,
                    stdin=subprocess.DEVNULL,
                    env=env,
                    pass_fds=part.plan.pass_fds() if part.plan else (),
                )
            return
        code = part.process.poll()
        if code is None:
            return
        if part.plan:
            part.plan.close()
            part.plan = None
        if active := diagnostics.current():
            active.job.child(sys.executable, now - part.began, code, restarted=part.failures > 0)
        part.process = None
        if code == 0:
            part.finished = True
            print(f"{part.name}: finished", flush=True)
            return
        if code == 2:  # a setting is wrong: trying again cannot help
            print(f"{part.name}: stopped, its settings are wrong", flush=True)
            part.finished = True
            return
        diagnostics.log("retry", "ExitCode", code=code)
        part.failures = 1 if now - part.began > 300 else part.failures + 1
        wait = min(LONGEST_WAIT_S, 2.0**part.failures)
        part.again = now + wait
        print(f"{part.name}: ended with code {code}, starting again in {wait:.0f} s", flush=True)

    def _end(self) -> None:
        for part in self.parts:
            if part.process:
                part.process.send_signal(signal.SIGINT)
        limit = time.monotonic() + 10
        for part in self.parts:
            if part.process:
                try:
                    part.process.wait(max(0.1, limit - time.monotonic()))
                except subprocess.TimeoutExpired:
                    part.process.kill()
                    part.process.wait()

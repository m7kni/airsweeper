"""Tiles, redrawn spectra, traces and SigMF files over HTTP, from invented signals with known answers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import random
import shutil
import socket
import threading
import time
import tracemalloc
import zlib
from collections import OrderedDict
from collections.abc import Callable
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest
from sigmf import sigmffile

from airsweeper.viewer import create_app
from airsweeper.viewer.media import catalogue, signal
from tests.viewer.test_app import _serving
from tests.viewer.test_edits import change, world
from tests.viewer.test_media_catalogue import (
    CENTRE,
    PLAN,
    RATE,
    SECRET,
    START,
    Made,
    Shelf,
    digest,
    message,
    newer,
    shelf,
)

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["shelf", "world"]

FULL = 2048.0  # of the invented receiver
SCALE = 8.0  # stored value for each unit of the original
HIDDEN = {"seconds": 4, "encrypted": "yes", "status": "encrypted"}
CLEAR = {"seconds": 4, "status": "ok"}
Wave = Callable[[np.ndarray], np.ndarray]  # seconds of the recording to parts of full scale


def tone(offset: float, level: float, start: float = -9e9, stop: float = 9e9) -> Wave:
    """A line this far from the middle of the clip, with its level in dB of full scale."""

    def wave(t: np.ndarray) -> np.ndarray:
        turns = np.exp(2j * np.pi * offset * t) * 10 ** (level / 20)
        return turns * ((t >= start) & (t < stop))

    return wave


STEADY = tone(0, -20)


@dataclass
class Cut(Made):
    """A clip with a signal of its own, written as the maker of the sets does it."""

    wave: Wave = STEADY
    full: float | None = FULL
    notes: tuple[dict[str, Any], ...] = ()

    def write(self, folder: Path) -> tuple[tuple, dict[str, str]]:
        count, frames = round(self.seconds * self.rate), []
        for first in range(0, count, self.rate):
            t = self.start + np.arange(first, min(count, first + self.rate)) / self.rate
            values = self.wave(t) * FULL * SCALE
            pairs = np.stack([values.real, values.imag], 1)
            for a, b in [] if self.kept is None else self.gaps(count):
                pairs[max(0, a - first) : max(0, b - first)] = 0
            frames.append(zstd.compress(np.rint(pairs).astype("<i2").tobytes()))
        body = b"".join(frames)
        first = round(self.start * RATE)
        when = (START + timedelta(seconds=self.start)).isoformat()
        about = {
            "core:datatype": "ci16_le",
            "core:sample_rate": self.rate,
            "core:version": "1.2.0",
            "core:hw": "invented receiver",
            "airsweeper:file": "/invented/one.zst",
            "airsweeper:source": "/invented/one.iq",
            "airsweeper:scale": SCALE,
        }
        if self.full:
            about["airsweeper:full_scale"] = self.full
        if self.kept is not None:
            about["airsweeper:kept_samples"] = self.kept
        place = {"core:sample_start": 0, "core:frequency": self.centre, "core:datetime": when}
        side = {"global": about, "captures": [place], "annotations": list(self.notes)}
        text = json.dumps(side).encode()
        self.key = digest(f"{first} {self.centre} {self.width} {self.seconds}")
        names = {f"clips/{self.key}.sigmf-data.zst": body, f"clips/{self.key}.sigmf-meta": text}
        for name, content in names.items():
            (folder / name).write_bytes(content)
        row = (
            *(self.key, self.centre, self.width, self.rate, count, first),
            *(round(self.seconds * RATE), when, self.seconds, SCALE, len(body)),
            *(hashlib.sha256(body).hexdigest(), 1, 12.0, "message"),
        )
        return row, {name: hashlib.sha256(text).hexdigest() for name, text in names.items()}

    def gaps(self, count: int) -> list[tuple[int, int]]:
        ends = [0, *(end for a, n in self.kept or () for end in (a, a + n)), count]
        return list(zip(ends[::2], ends[1::2], strict=True))


BINS, ROWS, EACH = 1024, 480, 0.125  # of the finest level
SPOT = (300, 700)  # the row and the column of the one bright place


class Bench(Shelf):
    """Sets whose stored spectrum has one bright place, and the viewer that shows them."""

    checked = True
    huge: dict[str, Any] | None = None  # another index in place of the ordinary one

    def spectrum(self, folder: Path) -> None:
        cells = np.random.default_rng(5).integers(20, 60, (ROWS, BINS)).astype(np.uint8)
        cells[SPOT] = 200
        coarse = cells.reshape(ROWS // 2, 2, BINS // 2, 2)
        self.cells = {
            (0, "mean"): cells,
            (1, "mean"): coarse.mean((1, 3)).round().astype(np.uint8),
            (1, "peak"): coarse.max((1, 3)),
        }
        tiles, digests, body = [], [], b""
        for (level, plane), values in self.cells.items():
            for row in range(0, len(values), 256):
                for column in range(0, values.shape[1], 256):
                    part = values[row : row + 256, column : column + 256]
                    tile = zlib.compress(part.tobytes())
                    place = [level, plane, row // 256, column // 256]
                    tiles.append([*place, len(body), len(tile), len(part)])
                    digests.append(hashlib.sha256(tile).hexdigest()[:32])
                    body += tile
        (folder / "tiles.bin").write_bytes(body)
        self.tiles = tiles
        levels = [
            {
                "bins": BINS >> n,
                "rows": ROWS >> n,
                "bin_hz": RATE / (BINS >> n),
                "row_seconds": EACH * 2**n,
                "planes": ["mean", "peak"][: n + 1],
            }
            for n in (0, 1)
        ]
        index = {
            "version": 1,
            "tile": 256,
            "db_low": -150.0,
            "db_step": 0.5,
            "window": "hann",
            "levels": levels,
            "tiles": tiles,
            "rate_hz": RATE,
            "centre_hz": CENTRE,
            "source": "/invented/one.iq",
            "gaps": [[7.5, 96]],
            **({"tile_digests": digests} if self.checked else {}),
        }
        (folder / "index.json").write_text(json.dumps(index | (self.huge or {})))

    def set(self, *clips: Made, **more: Any) -> Path:
        folder = self.write(list(clips), **more)
        assert self.read()
        return folder

    def get(self, path: str, status: int = 200, **asked: Any) -> httpx.Response:
        if not self.world.clients:
            self.world.browser()
        reply = self.world.clients[-1].get(f"/api/v1{path}", params=asked)
        assert reply.status_code == status, reply.text
        said = str(reply.headers) + (reply.text if "json" in reply.headers["content-type"] else "")
        for private in ("/invented", str(self.root), PLAN, *self.names()):
            assert private not in said
        return reply

    def names(self) -> list[str]:
        """The file names of the clips."""
        return [key for (key,) in self.world.pg.execute("SELECT key FROM viewer_derived.clip")]

    def stretch(self, what: str, hz: int, start: float, seconds: float, **more: Any) -> Any:
        place = {"frequency": hz, "first": round(start * RATE), "samples": round(seconds * RATE)}
        return self.get(f"/recordings/{self.recording().hex}/{what}", **place, **more)

    def of(self, what: str, hz: int, second: int, **more: Any) -> Any:
        return self.get(f"/items/{self.keys[f'{hz} {second}']}/{what}", **more)

    def failed(self, reply: httpx.Response) -> str:
        return reply.json()["error"]["code"]


@pytest.fixture
def bench(shelf: Shelf) -> Bench:
    return Bench(shelf.world, shelf.root)


def picture(reply: httpx.Response) -> tuple[dict[str, Any], np.ndarray]:
    """What a reply says, and its levels in dB."""
    said = reply.json()
    cells = np.frombuffer(base64.b64decode(said["values"]), np.uint8)
    return said, said["level_low"] + said["level_step"] * cells.reshape(
        said["rows"], said["columns"]
    ).astype(float)


def codes(reply: httpx.Response) -> list[str]:
    return [one["code"] for one in reply.json()["why"]]


def test_a_tile_reads_only_its_own_bytes(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.load(message(20))
    folder = bench.set()
    base = f"/recordings/{bench.recording().hex}/spectrum"
    about = bench.get(base).json()
    assert (about["source"], about["tile"], about["seconds"]) == ("stored", 256, 60)
    assert about["gaps"] == [{"second": 7.5, "samples": 96}]
    assert [(one["bin_hz"], one["row_seconds"]) for one in about["levels"]] == [
        (93.75, 0.125),
        (187.5, 0.25),
    ]
    # A Hann window makes a line one and a half columns wide.
    assert [one["resolution_hz"] for one in about["levels"]] == pytest.approx([140.625, 187.5])

    read = []
    for name in ("read", "pread"):
        real = getattr(os, name)

        def count(*args, real=real):
            read.append(real(*args))
            return read[-1]

        monkeypatch.setattr(signal.files.os, name, count)
    reply = bench.get(f"{base}/0/mean/1/2")
    monkeypatch.undo()
    [length] = [tile[5] for tile in bench.tiles if tile[:4] == [0, "mean", 1, 2]]
    assert sum(map(len, read)) == length < (folder / "spectrum/tiles.bin").stat().st_size / 5
    assert reply.headers.get_list("cache-control") == ["private, no-cache"]
    checked = bench.world.browser().get(
        f"/api/v1{base}/0/mean/1/2", headers={"if-none-match": reply.headers["etag"]}
    )
    assert checked.status_code == 304 and not checked.content
    said = json.loads(reply.headers["signal"])
    cells = np.frombuffer(reply.content, np.uint8).reshape(said["rows"], said["columns"])
    assert np.array_equal(cells, bench.cells[0, "mean"][256:512, 512:768])
    [[row, column]] = np.argwhere(cells == 200)
    assert said["first_row_second"] + row * said["row_seconds"] == (SPOT[0] + 0.5) * EACH
    middle = CENTRE - RATE / 2 + SPOT[1] * RATE / BINS
    assert said["low_hz"] + column * said["bin_hz"] == middle
    assert (said["source"], said["resolution_seconds"]) == ("stored", 0.125)
    assert said["level_low"] + 200 * said["level_step"] == -50

    # A coarse column is the middle of the fine ones that it joins.
    peak = bench.get(f"{base}/1/peak/0/1")
    said = json.loads(peak.headers["signal"])
    cells = np.frombuffer(peak.content, np.uint8).reshape(said["rows"], said["columns"])
    [[row, column]] = np.argwhere(cells == 200)
    assert abs(said["low_hz"] + column * said["bin_hz"] - middle) == 93.75 / 2

    for missing in ("0/peak/0/0", "2/mean/0/0", "0/mean/2/0", "0/mean/0/4", "0/..%2F/0/0"):
        assert bench.failed(bench.get(f"{base}/{missing}", 404)) in ("no_tile", "not_found")
    # Damage counts only for the tile that it is in.
    [offset] = [tile[4] for tile in bench.tiles if tile[:4] == [0, "mean", 0, 0]]
    with (folder / "spectrum/tiles.bin").open("r+b") as file:
        file.seek(offset + 50)
        file.write(b"damaged")
    assert bench.failed(bench.get(f"{base}/0/mean/0/0", 409)) == "file_changed"
    assert bench.get(f"{base}/0/mean/1/2").content == reply.content
    shutil.rmtree(folder)
    assert bench.failed(bench.get(f"{base}/0/mean/1/2", 404)) == "folder_missing"


def test_a_spectrum_with_gap_durations_in_seconds(bench: Bench) -> None:
    bench.load(message(20))
    bench.huge = {"gaps": [[2, 0.125], [11, 1.0]]}
    bench.set()
    path = f"/recordings/{bench.recording().hex}/spectrum"
    assert bench.get(path).json()["gaps"] == [
        {"second": 2, "samples": RATE // 8},
        {"second": 11, "samples": RATE},
    ]
    assert bench.get(path + "/0/mean/0/0").content == bench.cells[0, "mean"][:256, :256].tobytes()


@pytest.mark.parametrize("lost", [-0.25, 1e300, "0.125", True])
def test_an_invalid_gap_length_is_refused(bench: Bench, lost: object) -> None:
    bench.load(message(20))
    bench.huge = {"gaps": [[2, lost]]}
    bench.set()
    path = f"/recordings/{bench.recording().hex}/spectrum"
    assert bench.failed(bench.get(path, 500)) == "bad_format"


def test_a_spectrum_that_cannot_be_checked_or_is_not_there(bench: Bench) -> None:
    bench.load(message(20))
    path = f"/recordings/{bench.recording().hex}/spectrum"
    assert bench.failed(bench.get(path, 404)) == "waiting"
    bench.checked = False
    bench.set()
    for more in ("", "/0/mean/0/0"):
        assert bench.failed(bench.get(path + more, 409)) == "spectrum_unchecked"
    assert bench.failed(bench.get("/recordings/..%2F..%2Fx/spectrum", 404)) == "not_found"
    assert bench.failed(bench.get("/recordings/xyz/spectrum", 400)) == "bad_recording"


def test_a_tone_is_at_the_right_frequency_time_and_level(bench: Bench) -> None:
    bench.load(message(20))
    bench.set(Cut(18, 8, wave=tone(2000, -23, 21, 24)))
    for size in (256, 1024, 4096):
        for window, wide in (("hann", 1.5), ("rectangular", 1), ("blackman", 1.727)):
            said, levels = picture(
                bench.of("redraw", CENTRE, 20, size=size, window=window, average=1)
            )
            assert (said["source"], said["why"], said["whole"]) == ("raw", [], True)
            assert said["reference"] == "full_scale"
            assert said["bin_hz"] == 16_000 / size
            assert said["resolution_hz"] == pytest.approx(wide * said["bin_hz"], rel=0.01)
            assert said["resolution_seconds"] == size / 16_000
            assert said["row_seconds"] == size / 16_000 / 2
            times = said["first_row_second"] + np.arange(said["rows"]) * said["row_seconds"]
            [on] = np.nonzero(levels.max(1) > -29.1)  # within 6 dB: half of the transform or more
            assert abs(times[on[0]] - 21) <= said["row_seconds"]
            assert abs(times[on[-1]] - 24) <= said["row_seconds"]
            row = levels[np.argmin(abs(times - 22.5))]
            assert said["low_hz"] + row.argmax() * said["bin_hz"] == CENTRE + 2000
            assert row.max() == pytest.approx(-23, abs=0.35)  # one step is 0.59 dB
            assert levels[times < 20.5].max() == -150
    # Only the usable width is drawn.
    assert said["low_hz"] >= CENTRE - 6000
    assert said["low_hz"] + (said["columns"] - 1) * said["bin_hz"] <= CENTRE + 6000

    # The stretch and the band that were asked for, with finer steps.
    said, levels = picture(
        bench.stretch(
            "redraw", CENTRE, 22, 1, low=CENTRE + 1000, high=CENTRE + 3000,
            size=1024, overlap=0.75, average=4, level_low=-60, level_high=-10,
        )
    )  # fmt: skip
    assert said["settings"] == {"size": 1024, "overlap": 0.75, "window": "hann", "average": 4}
    assert said["row_seconds"] == 4 * 256 / 16_000
    assert said["resolution_seconds"] == (1024 + 3 * 256) / 16_000
    assert abs(said["first"] - 22 * RATE) <= 6 and said["seconds"] == pytest.approx(1, abs=0.02)
    assert CENTRE + 1000 <= said["low_hz"] < CENTRE + 1016
    assert said["low_hz"] + (said["columns"] - 1) * said["bin_hz"] <= CENTRE + 3000
    assert levels.max(1) == pytest.approx(np.full(said["rows"], -23), abs=0.1)

    # Without settings, a picture fits. A place shorter than a transform grows to one.
    assert picture(bench.of("redraw", CENTRE, 20))[0]["rows"] <= 1024
    said, _ = picture(bench.stretch("redraw", CENTRE, 22, 0.001, size=2048))
    assert (said["rows"], said["seconds"]) == (1, 2048 / 16_000)
    assert abs(said["first_row_second"] - 22) < 0.01


def test_averaging_is_of_power(bench: Bench) -> None:
    bench.load(message(20))
    bench.set(Cut(19, 4, wave=tone(0, -20, 20, 21)))  # one second of the four
    _, levels = picture(
        bench.of("redraw", CENTRE, 20, size=512, overlap=0, average=125, level_low=-80)
    )
    assert levels.shape[0] == 1
    assert levels.max() == pytest.approx(-20 + 10 * math.log10(0.25), abs=0.3)


LIMITS: tuple[tuple[dict[str, Any], str], ...] = (
    ({"size": 100}, "bad_size"),
    ({"size": 32}, "bad_size"),
    ({"size": 131072}, "bad_size"),
    ({"overlap": 0.99}, "bad_overlap"),
    ({"overlap": -0.1}, "bad_overlap"),
    ({"overlap": "nan"}, "bad_number"),
    ({"window": "../x"}, "bad_window"),
    ({"average": 5000}, "bad_average"),
    ({"average": 0}, "bad_number"),
    ({"level_low": -300}, "bad_levels"),
    ({"level_high": 21}, "bad_levels"),
    ({"level_low": -50, "level_high": -45}, "bad_levels"),
    ({"low": CENTRE + 1, "high": CENTRE}, "bad_frequencies"),
    ({"low": "1e999"}, "bad_number"),
    ({"first": 5}, "bad_range"),
    ({"first": -5, "samples": 1}, "bad_number"),
    ({"first": 1 << 60, "samples": 1}, "bad_number"),
    ({"averge": 5}, "bad_setting"),
    ({"size": ["256", "512"]}, "bad_setting"),
    ({"frequency": 5}, "bad_setting"),
    ({"size": 65536}, "size_too_large"),
)


def test_settings_have_limits(bench: Bench) -> None:
    bench.load(message(20))
    bench.set(Cut(19, 3))
    for asked, code in LIMITS:
        reply = bench.get(f"/items/{bench.keys[f'{CENTRE} 20']}/redraw", 400, **asked)
        assert bench.failed(reply) == code, asked


def test_a_place_without_a_clip_gets_the_stored_spectrum(bench: Bench) -> None:
    bench.load(
        message(20),
        ("secret", "calls", "dmr", SECRET, 40, HIDDEN),
        (
            "faint",
            "observations",
            "unknown",
            CENTRE - 25_000,
            20,
            {"duration_s": 0.5, "snr_db": 25.0},
        ),
    )
    weak = ("observation", "unknown", CENTRE - 25_000, "under 9 dB over noise", 1)
    bench.set(Cut(19, 3), skipped=(weak,))
    bright = CENTRE - RATE // 2 + SPOT[1] * RATE // BINS
    for reply, why in (
        (bench.stretch("redraw", CENTRE, 40, 2), ["other"]),
        (bench.stretch("trace", CENTRE, 40, 2), ["other"]),
        (bench.of("redraw", CENTRE, 20, first=40 * RATE, samples=RATE), ["outside"]),
        (bench.of("redraw", CENTRE, 20, low=CENTRE + 9000, high=CENTRE + 9500), ["outside"]),
        (bench.of("redraw", CENTRE - 25_000, 20), ["too_weak"]),
        (bench.of("redraw", SECRET, 40), ["encrypted"]),
        (bench.stretch("redraw", SECRET, 41, 1), ["encrypted"]),
        (bench.stretch("redraw", bright, 37, 1), ["other"]),
    ):
        said, levels = picture(reply)
        assert (said["source"], codes(reply), said["clip"]) == ("stored", why, None)
        assert said["why"][0]["message"]
        assert (said["bin_hz"], said["row_seconds"]) == (93.75, 0.125)
        assert said["resolution_hz"] == pytest.approx(140.625)
    # The last one shows the bright place where it is.
    [[row, column]] = np.argwhere(levels == -50)
    assert said["first_row_second"] + row * said["row_seconds"] == (SPOT[0] + 0.5) * EACH
    assert said["low_hz"] + column * said["bin_hz"] == CENTRE - RATE / 2 + SPOT[1] * RATE / BINS
    assert (said["first"], said["samples"]) == (37 * RATE, RATE)
    # A part of what was asked for is in the clip.
    said = bench.stretch("redraw", CENTRE, 18, 2).json()
    assert (said["source"], said["whole"], said["first"]) == ("raw", False, 19 * RATE)
    # Beyond the recording there is nothing at all.
    reply = bench.stretch("redraw", CENTRE, 400, 2)
    assert (reply.json()["source"], codes(reply)) == (None, ["other", "outside_recording"])
    bench.load(message(5), ordinal=2)
    reply = bench.of("redraw", CENTRE, 5)
    assert (reply.json()["source"], codes(reply)) == (None, ["waiting"])


@pytest.mark.parametrize("already_published", [False, True], ids=["first", "replacement"])
def test_redraw_uses_one_snapshot_during_publication(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, already_published: bool
) -> None:
    bench.load(message(20))
    if already_published:
        bench.set()
    bench.huge = {"db_low": -140.0}
    bench.write([], attempt=2)

    find = signal._find

    async def publish_after_selection(*args, **kwargs):
        place = await find(*args, **kwargs)
        # Finish the real refresh on another connection before the request can use its fallback.
        assert await asyncio.to_thread(bench.read)
        return place

    with monkeypatch.context() as patch:
        patch.setattr(signal, "_find", publish_after_selection)
        reply = bench.of("redraw", CENTRE, 20)
    said = reply.json()
    if already_published:
        assert (said["source"], codes(reply), said["level_low"]) == ("stored", ["other"], -150.0)
    else:
        assert (said["source"], codes(reply)) == (None, ["waiting"])

    # A new request sees the published spectrum rather than an old or missing one.
    reply = bench.of("redraw", CENTRE, 20)
    assert (reply.json()["source"], codes(reply), reply.json()["level_low"]) == (
        "stored",
        ["other"],
        -140.0,
    )


def test_measure_reads_each_frame_once_and_keeps_the_trace(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.load(message(20))
    bench.set(Cut(18, 12, rate=48000, width=30000, wave=tone(2000, -23)))
    old = bench.of("trace", CENTRE, 20, points=4096).json()
    picture = bench.of("redraw", CENTRE, 20)
    [clip] = bench.of("clips", CENTRE, 20).json()["clips"]
    read = []
    pread = os.pread

    def count(*args):
        chunk = pread(*args)
        read.append(len(chunk))
        return chunk

    with monkeypatch.context() as patch:
        patch.setattr(os, "pread", count)
        reply = bench.of("measure", CENTRE, 20)
    result = reply.json()
    assert result["retained"] == clip
    assert sum(read) == sum(p.stat().st_size for p in bench.root.rglob("*.sigmf-data.zst"))
    assert len(reply.content) < len(picture.content) // 2
    trace, image = result["trace"], result["image"]
    assert trace == {k: v for k, v in old.items() if k not in ("phase_radians", "strength_db")}
    assert image["rows"] <= 440
    assert image == bench.of("redraw", CENTRE, 20, average=image["settings"]["average"]).json()
    assert image["clip"] == trace["clip"] == clip["clip"]


def test_measure_keeps_short_off_centre_ranges_and_rechecks_the_file(bench: Bench) -> None:
    bench.load(message(20))
    folder = bench.set(Cut(20, 2, wave=tone(1000, -20)))
    path = f"/recordings/{bench.recording().hex}"
    for first in (20 * RATE, 21 * RATE + 5, 22 * RATE - 53):
        params = {"first": first, "samples": 53, "frequency": CENTRE + 1000}
        band = {"low": CENTRE - 400, "high": CENTRE + 1500}
        reply = bench.get(path + "/measure", **params, **band).json()
        trace = bench.get(path + "/trace", **params, points=4096).json()
        assert reply["trace"] == {
            k: v for k, v in trace.items() if k not in ("phase_radians", "strength_db")
        }
        assert reply["image"] == bench.get(path + "/redraw", **params, **band).json()
    for outside in ({"high": CENTRE + 6001}, {"samples": 54}):
        assert codes(bench.get(path + "/measure", **(params | outside))) == ["outside"]
    with next(folder.rglob("*.sigmf-data.zst")).open("r+b") as stream:
        stream.seek(-5, os.SEEK_END)
        stream.write(b"wrong")
    assert codes(bench.get(path + "/measure", **params)) == ["file_changed"]


def test_measure_picks_the_first_uninterrupted_clip_or_the_named_one(bench: Bench) -> None:
    bench.load(message(20))
    partly = Cut(20, 2, width=6000, kept=[[0, 16000]])
    bench.set(
        partly,
        Cut(20, 2, width=8000, wave=tone(300, -20)),
        Cut(20, 2, width=12000, wave=tone(-400, -20)),
        spoil=lambda db: newer({partly.key: 1})(db),
    )
    skipped, best, other = bench.of("clips", CENTRE, 20).json()["clips"]
    assert skipped["partly_silent"]
    assert bench.of("measure", CENTRE, 20).json()["retained"] == best
    named = bench.of("measure", CENTRE, 20, clip=other["clip"]).json()
    assert named["retained"] == other
    assert named["trace"]["frequency_hz"][100] == pytest.approx(CENTRE - 400, abs=1)


def test_measure_requires_a_complete_clip_and_keeps_the_trace_limit(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.load(message(20), message(25))
    cut = Cut(20, 2, kept=[[0, 16000]])
    bench.set(cut, Cut(25, 2), spoil=lambda db: newer({cut.key: 1})(db))
    assert codes(bench.of("measure", CENTRE, 20)) == ["incomplete"]
    monkeypatch.setattr(signal, "_MOST_TRACE", 16000)
    refusal = bench.of("measure", CENTRE, 25)
    assert codes(refusal) == ["too_much"]
    assert "trace" not in refusal.json() and "image" not in refusal.json()
    clip = refusal.json()["retained"]
    shorter = bench.of("measure", CENTRE, 25, first=clip["first"], samples=RATE, clip=clip["clip"])
    assert shorter.json()["trace"]["samples"] == RATE
    wrong = bench.of("measure", CENTRE, 25, clip="b" * 32, status=409)
    assert bench.failed(wrong) == "clip_changed"


def test_strength_frequency_and_phase_come_from_one_clip(bench: Bench) -> None:
    bench.load(message(20))

    def keyed(t: np.ndarray) -> np.ndarray:
        """1 kHz up for a second, then 500 Hz down and 10 dB weaker. The phase has no jump."""
        late = np.maximum(t - 21, 0)
        turns = 1000 * np.minimum(t, 21) - 500 * late
        other = 0.3 * np.exp(2j * np.pi * -5500 * t)  # a strong neighbour outside the width
        return np.exp(2j * np.pi * turns) * np.where(late > 0, 10**-1.5, 0.1) + other

    bench.set(Cut(20, 2, wave=keyed), Cut(19, 1, wave=tone(0, -3)))
    said = bench.of("trace", CENTRE, 20, points=200, width=6000).json()
    drawn = bench.of("redraw", CENTRE, 20, size=1024).json()
    assert said["source"] == "raw" and said["clip"] == drawn["clip"]
    assert (said["points"], said["point_seconds"], said["resolution_seconds"]) == (200, 0.01, 0.01)
    times = said["first_point_second"] + np.arange(200) * said["point_seconds"]
    early, late = (times > 20.05) & (times < 20.95), (times > 21.05) & (times < 21.95)
    strength, freq, phase = (
        np.array(said[name]) for name in ("strength_db", "frequency_hz", "phase_radians")
    )
    assert strength[early] == pytest.approx(np.full(early.sum(), -20), abs=0.05)
    assert strength[late] == pytest.approx(np.full(late.sum(), -30), abs=0.05)
    assert freq[early] == pytest.approx(np.full(early.sum(), CENTRE + 1000), abs=1)
    assert freq[late] == pytest.approx(np.full(late.sum(), CENTRE - 500), abs=1)
    slope = np.diff(phase) / said["point_seconds"] / (2 * np.pi)
    assert slope[early[1:] & early[:-1]] == pytest.approx(1000, abs=2)
    assert slope[late[1:] & late[:-1]] == pytest.approx(-500, abs=2)

    # The channel that is asked for need not be the middle of the clip.
    said = bench.stretch("trace", CENTRE + 1000, 20.2, 0.5, points=5).json()
    assert (said["centre_hz"], said["width_hz"]) == (CENTRE + 1000, 10_000)
    assert np.ptp(said["phase_radians"]) < 0.05
    key = bench.keys[f"{CENTRE} 20"]
    for wrong, code in (
        ({"width": 12_001}, "bad_width"),
        ({"width": 0}, "bad_width"),
        ({"points": 5000}, "bad_points"),
        ({"points": 0}, "bad_number"),
    ):
        assert bench.failed(bench.get(f"/items/{key}/trace", 400, **wrong)) == code


def test_a_receiver_without_a_known_full_scale(bench: Bench) -> None:
    bench.load(message(20))
    bench.set(Cut(19, 3, wave=tone(0, 0), full=None))
    said, levels = picture(bench.of("redraw", CENTRE, 20, level_low=-20, level_high=20))
    assert said["reference"] == "original_value"
    assert levels.max() == 20  # it is far above
    said = bench.of("trace", CENTRE, 20).json()
    assert said["reference"] == "original_value"
    assert np.median(said["strength_db"]) == pytest.approx(20 * math.log10(FULL), abs=0.02)


def test_a_clip_downloads_as_a_sigmf_pair(bench: Bench, tmp_path: Path) -> None:
    decoded = {
        "core:sample_start": 16_000,
        "core:sample_count": 16_000,
        "core:freq_lower_edge": CENTRE - 5000,
        "core:freq_upper_edge": CENTRE + 5000,
        "core:label": "example",
        "airsweeper:kind": "message",
        "airsweeper:path": "/invented/one.iq",
    }
    bench.load(message(20, duration_s=1.0), message(21), message(40))
    bench.set(Cut(19, 3.5, notes=(decoded,)), Cut(39, 3))
    client = bench.world.browser()
    [clip] = bench.of("clips", CENTRE, 20).json()["clips"]
    assert (clip["samples"], clip["rate_hz"], clip["state"]) == (336_000, 16_000, "available")
    before = bench.of("clip.sigmf-meta", CENTRE, 20).json()
    assert before["global"]["airsweeper:owner_notes"] == []
    mine, other = bench.keys[f"{CENTRE} 20"], bench.keys[f"{CENTRE} 40"]
    change(client, "note", "sounds odd", mine)
    change(client, "tag", True, mine, tag="Example")
    change(client, "correction", "good bye", mine, subject="text")
    change(client, "note", "another clip", other)
    change(client, "favourite", True, bench.keys[f"{CENTRE} 21"])

    data = bench.of("clip.sigmf-data", CENTRE, 20, clip=clip["clip"])
    meta = bench.of("clip.sigmf-meta", CENTRE, 20, clip=clip["clip"])
    names = [reply.headers["content-disposition"].split('"')[1] for reply in (data, meta)]
    assert names == [f"airsweeper-{clip['clip']}.sigmf-{end}" for end in ("data", "meta")]
    for name, reply in zip(names, (data, meta), strict=True):
        (tmp_path / name).write_bytes(reply.content)
    # The library compares the checksum, and the metadata with the published schema.
    pair = sigmffile.fromfile(str(tmp_path / names[1]))
    pair.validate()
    assert pair.sample_count == 56_000 == clip["bytes"] / 4
    t = 19 + np.arange(56_000) / 16_000
    values = np.frombuffer(data.content, "<i2").reshape(-1, 2)
    stored = values[:, 0] + 1j * values[:, 1]
    assert np.abs(stored / (SCALE * FULL) - STEADY(t)).max() < 1e-3
    assert pair.get_captures()[0] == {
        "core:sample_start": 0,
        "core:frequency": CENTRE,
        "core:datetime": "2025-01-01T10:00:19.000000Z",
    }

    after = meta.json()
    del decoded["airsweeper:path"]
    assert after["annotations"] == [decoded]
    note, short = after["global"].pop("airsweeper:owner_notes")
    assert short == {  # nothing says how long it was
        "event_key": bench.keys[f"{CENTRE} 21"],
        "frequency_hz": CENTRE,
        "sample_start": 32_000,
        "favourite": True,
    }
    assert note == {
        "event_key": mine,
        "frequency_hz": CENTRE,
        "sample_start": 16_000,
        "sample_count": 16_000,
        "note": "sounds odd",
        "tags": ["Example"],
        "corrections": {"text": "good bye"},
    }
    del before["global"]["airsweeper:owner_notes"]
    assert after == before
    head = client.head(f"/api/v1/items/{mine}/clip.sigmf-data")
    assert (head.headers["content-length"], head.content) == ("224000", b"")


def test_clip_metadata_reuses_sample_digest(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.load(message(20))
    folder = bench.set(cut := Cut(19, 3.5))
    client = bench.world.browser()
    key = bench.keys[f"{CENTRE} 20"]
    url = f"/api/v1/items/{key}/clip.sigmf-meta"
    path = folder / "clips" / f"{cut.key}.sigmf-data.zst"
    expected = hashlib.sha512(zstd.decompress(path.read_bytes())).hexdigest()
    real, calls = zstd.decompress, []

    def count(data):
        calls.append(len(data))
        return real(data)

    monkeypatch.setattr(zstd, "decompress", count)
    assert client.get(url).json()["global"]["core:sha512"] == expected
    first = len(calls)
    change(client, "note", "new note", key)
    again = client.get(url).json()["global"]
    assert again["core:sha512"] == expected
    assert again["airsweeper:owner_notes"][0]["note"] == "new note"
    assert first > 0 and len(calls) == first, "repeated metadata decompressed samples"
    path.write_bytes(bytes(path.stat().st_size))
    assert client.get(url).status_code == 409


def test_clip_head_and_byte_ranges(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.load(message(20))
    folder = bench.set(cut := Cut(19, 3.5, wave=tone(527, -20)))
    client = bench.world.browser()
    url = f"/api/v1/items/{bench.keys[f'{CENTRE} 20']}/clip.sigmf-data"
    path = folder / "clips" / f"{cut.key}.sigmf-data.zst"
    expected = zstd.decompress(path.read_bytes())
    real, calls = zstd.decompress, []

    def count(data):
        calls.append(len(data))
        return real(data)

    monkeypatch.setattr(zstd, "decompress", count)
    held = signal.Space._held
    head = client.head(url)
    assert head.status_code == 200 and int(head.headers["content-length"]) == len(expected)
    assert not calls, "HEAD decompressed clip samples"
    assert signal.Space._held == held
    part = client.get(url, headers={"range": "bytes=63999-64005"})
    assert part.status_code == 206 and part.content == expected[63999:64006]
    assert part.headers["content-range"] == f"bytes 63999-64005/{len(expected)}"
    assert len(calls) == 2 and signal.Space._held == held
    assert client.get(url, headers={"range": "bytes=-3"}).content == expected[-3:]
    assert client.get(url, headers={"range": f"bytes={len(expected)}-"}).status_code == 416
    assert len(calls) == 3 and signal.Space._held == held
    path.unlink()
    assert client.head(url).status_code == 404


def test_every_channel_in_a_clip_counts(bench: Bench) -> None:
    """The catalogue gives a wide clip for a clear item. What else is in it must not get out."""
    near, edge = CENTRE + 12_500, CENTRE + 14_500  # the second lies beyond the usable width
    dab = CENTRE + 5000
    bench.load(
        message(5),
        message(20),
        message(35),
        message(50),
        ("a", "calls", "dmr", near, 5, HIDDEN),
        ("b", "calls", "dmr", edge, 20, HIDDEN),
        ("c", "calls", "dmr", near, 40, HIDDEN),
    )
    wide: dict[str, Any] = {"width": 28_000.0, "rate": 32_000}
    bench.set(
        Cut(4, 6, **wide),
        Cut(19, 6, **wide),
        Cut(34, 3, **wide),
        Cut(49, 3, centre=CENTRE - 5000, width=11_000.0),
        Cut(49, 3, centre=CENTRE + 5000, width=11_000.0),
        skipped=(("observation", "unknown", dab + 6000, "DAB band", 1),),
    )
    # At 11 kHz up there is an excluded band, so every wide clip is refused for that already.
    assert codes(bench.of("redraw", CENTRE, 35)) == ["excluded"]
    [one] = bench.of("clips", CENTRE, 50).json()["clips"]
    assert one["centre_hz"] == CENTRE - 5000

    bench.world.pg.execute("DELETE FROM viewer_derived.clip_skip")
    for second in (5, 20):
        assert len(bench.item(CENTRE, second).clips) == 1
        reply = bench.of("clips", CENTRE, second)
        assert (reply.json()["clips"], codes(reply)) == ([], ["encrypted"])
        for what in ("redraw", "trace"):
            said = bench.of(what, CENTRE, second)
            assert (said.json()["source"], codes(said)) == ("stored", ["encrypted"])
            said = bench.stretch(what, CENTRE, second, 1)
            assert (said.json()["source"], codes(said)) == ("stored", ["encrypted"])
        key = bench.keys[f"{CENTRE} {second}"]
        for part in ("data", "meta"):
            reply = bench.get(f"/items/{key}/clip.sigmf-{part}", 403)
            assert bench.failed(reply) == "encrypted"
    assert bench.of("redraw", CENTRE, 35).json()["source"] == "raw"
    # The same clip, once more is known about it.
    bench.world.pg.execute(
        "UPDATE radio.event SET sample_start=%s WHERE freq_hz=%s AND sample_start=%s",
        (35 * RATE, near, 40 * RATE),
    )
    assert codes(bench.of("redraw", CENTRE, 35)) == ["encrypted"]


def test_an_encrypted_call_that_is_covered_on_one_channel_only(bench: Bench) -> None:
    """A clear call in the other slot covers it where both are heard, but not on its other side."""
    beside = CENTRE + 6000
    one = {"slot": 1, "source": "EX-1", "destination": "EX-TG1"}
    two = {"slot": 2, "source": "EX-2", "destination": "EX-TG2"}
    bench.load(
        ("a", "calls", "dmr", CENTRE, 20, {**HIDDEN, **one}),
        ("b", "calls", "dmr", beside, 20, {**CLEAR, **two}),
    )
    bench.set(Cut(20, 4, width=14_000.0, rate=20_000))
    assert len(bench.item(beside, 20).clips) == 1
    assert codes(bench.of("redraw", beside, 20)) == ["encrypted"]


def test_a_shown_clip_has_nothing_that_the_catalogue_refuses(bench: Bench) -> None:
    dice = random.Random(27)
    offsets = [step * 3125 for step in range(-8, 9)]
    calls = {}
    for n in range(26):
        place = CENTRE + dice.choice(offsets), dice.randrange(56)
        more = HIDDEN if dice.random() < 0.4 else CLEAR
        parties = {"source": f"EX-{dice.randrange(3)}", "destination": "EX-TG1"}
        slot = {"slot": dice.choice([1, 2])}
        calls[place] = (
            f"c{n}",
            "calls",
            "dmr",
            *place,
            {**more, **parties, **slot, "seconds": dice.choice([1, 3])},
        )
    bench.load(*calls.values())
    clips = [
        Cut(dice.randrange(54), dice.choice([2, 5]), centre=CENTRE + dice.choice(offsets),
            width=dice.choice([9000.0, 12_000.0, 24_000.0]), rate=32_000)
        for _ in range(24)
    ]  # fmt: skip
    clips = list({(one.start, one.centre, one.width, one.seconds): one for one in clips}.values())
    band = ("observation", "unknown", CENTRE + 27_000, "DAB band", 1)
    bench.set(*clips, skipped=(band,))
    everything = {one.key: one for one in clips}
    shown = set()
    for one in clips:
        listed = bench.stretch("clips", one.centre, one.start, one.seconds).json()["clips"]
        names = ("first", "samples", "centre_hz", "usable_hz")
        shown |= {tuple(found[name] for name in names) for found in listed}
    assert 3 < len(shown) < len(everything) - 3

    async def refused(conn) -> list[tuple]:
        """The clips with a frequency at which the catalogue refuses them, asked every 500 Hz."""
        out = []
        for one in clips:
            first, samples = round(one.start * RATE), round(one.seconds * RATE)
            half = int(one.width / 2)
            for freq in (*range(one.centre - half, one.centre + half, 500), one.centre + half):
                found = await catalogue.at(conn, bench.recording(), freq, first, samples)
                if one.key not in {clip.key for clip in found.clips}:
                    out.append((first, samples, one.centre, one.width))
                    break
        return out

    against = bench.ask(refused)
    assert against
    assert not set(against) & shown


def test_open_control_of_a_network_that_encrypts(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    carrier = ("observation", "unknown", CENTRE + 200, "a text of next year", 9)
    bench.load(
        ("control", "messages", "tetra", CENTRE, 20, {"seconds": 0.01}),
        ("control", "messages", "tetra", CENTRE + 25_000, 20, {"seconds": 0.01}),
    )
    slots = [[16_000, 800], [24_000, 800]]
    quiet = Cut(19, 3, protocol="tetra", kept=slots, wave=tone(500, -20))
    # One without silence holds the traffic of the carrier, whatever it was cut for.
    loud = Cut(19, 3, centre=CENTRE + 25_000, protocol="example")
    key = lambda one: digest(f"{19 * RATE} {one.centre} {one.width} {one.seconds}")
    other = ("observation", "unknown", CENTRE + 25_000, "a text of next year", 9)
    bench.set(
        quiet,
        loud,
        skipped=(carrier, other),
        spoil=newer({key(quiet): 1}, {"a text of next year": "tetra-carrier"}),
    )
    said, levels = picture(bench.of("redraw", CENTRE, 20, size=64, overlap=0, average=1))
    assert said["source"] == "raw"
    assert [(one["first"], one["samples"]) for one in said["silent"]] == [
        (19 * RATE, RATE),
        (20 * RATE + 4800, 48_000 - 4800),
        (20 * RATE + 52_800, 2 * RATE - 52_800),
    ]
    times = said["first_row_second"] + np.arange(said["rows"]) * said["row_seconds"]
    assert set(np.round(times[levels.max(1) > -40], 1)) == {20.0, 20.5}
    line = bench.of("trace", CENTRE, 20, points=300).json()["strength_db"]
    assert [n for n, value in enumerate(line) if value is not None] == [
        *range(100, 105),
        *range(150, 155),
    ]
    meta = bench.of("clip.sigmf-meta", CENTRE, 20).json()
    assert meta["global"]["airsweeper:kept_samples"] == slots
    assert codes(bench.stretch("redraw", CENTRE, 20, 1)) == ["encrypted"]
    assert len(bench.item(CENTRE + 25_000, 20).clips) == 1
    assert codes(bench.of("redraw", CENTRE + 25_000, 20)) == ["encrypted"]
    monkeypatch.setattr(signal, "_MOST_SILENT", 2)
    for what in ("redraw", "trace"):
        reply = bench.get(f"/items/{bench.keys[f'{CENTRE} 20']}/{what}", 400)
        assert bench.failed(reply) == "too_much"


def test_files_and_items_that_go_or_change(bench: Bench) -> None:
    bench.load(message(20))
    folder = bench.set(cut := Cut(19, 3))
    path = folder / "clips" / f"{cut.key}.sigmf-data.zst"
    old = bench.of("clips", CENTRE, 20).json()["clips"][0]["clip"]
    key = bench.keys[f"{CENTRE} 20"]
    stored = path.read_bytes()

    def refused(code: str, status: int) -> None:
        assert codes(bench.of("redraw", CENTRE, 20))[0] == code
        assert bench.failed(bench.get(f"/items/{key}/clip.sigmf-data", status)) == code

    wrong = bytearray(stored)
    wrong[len(wrong) // 2] ^= 1
    path.write_bytes(wrong)  # before it was ever read
    refused("file_changed", 409)
    path.write_bytes(stored)
    assert bench.of("redraw", CENTRE, 20).json()["source"] == "raw"
    path.write_bytes(wrong)  # after it was read and measured
    assert codes(bench.of("redraw", CENTRE, 20)) == ["file_changed"]
    # Another second of the clip is still good.
    good = {"first": 21 * RATE + 4800, "samples": RATE // 2}
    assert bench.of("redraw", CENTRE, 20, **good).json()["source"] == "raw"
    path.unlink()
    refused("file_missing", 404)
    path.symlink_to(folder / "clips.db")
    refused("file_refused", 403)
    path.unlink()
    path.write_bytes(stored)

    # A newer set has another clip for the item. The old name must not lead to other samples.
    bench.set(Cut(19, 3, wave=tone(1000, -10)), attempt=2)
    [new] = bench.of("clips", CENTRE, 20).json()["clips"]
    assert new["clip"] != old
    for what in ("redraw", "trace", "clip.sigmf-data", "clip.sigmf-meta"):
        reply = bench.get(f"/items/{key}/{what}", 409, clip=old)
        assert bench.failed(reply) == "clip_changed"
        bench.of(what, CENTRE, 20, clip=new["clip"])
    shutil.rmtree(bench.root)
    bench.root.mkdir()
    assert bench.failed(bench.get(f"/items/{key}/redraw", 503)) == "storage_missing"
    bench.world.pg.execute("DELETE FROM radio.event")
    for what in ("clips", "redraw", "trace", "clip.sigmf-data", "clip.sigmf-meta"):
        assert bench.failed(bench.get(f"/items/{key}/{what}", 404)) == "no_item"


def test_damage_during_a_download_cannot_pass_for_a_whole_file(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.load(message(20))
    folder = bench.set(cut := Cut(0, 30))
    path = folder / "clips" / f"{cut.key}.sigmf-data.zst"
    real, sent = signal._part, []

    def damaged(*args):
        sent.append(args)
        if len(sent) == 5:
            path.write_bytes(bytes(path.stat().st_size))
        return real(*args)

    with _serving(create_app(bench.world.settings)) as port:
        url = f"http://127.0.0.1:{port}/api/v1/items/{bench.keys[f'{CENTRE} 20']}/clip.sigmf-data"
        assert len(httpx.get(url).content) == 4 * 30 * 16_000
        monkeypatch.setattr(signal, "_part", damaged)
        with pytest.raises(httpx.RemoteProtocolError):
            httpx.get(url)
    assert len(sent) == 5


def test_a_dropped_request_stops_work(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.load(message(20))
    bench.set(Cut(0, 60))
    read = []
    real = signal._part

    def slowly(*args):
        read.append(time.monotonic())
        time.sleep(0.1)
        return real(*args)

    key = bench.keys[f"{CENTRE} 20"]
    with _serving(create_app(bench.world.settings)) as port:
        url = f"http://127.0.0.1:{port}/api/v1/items/{key}"
        assert httpx.get(f"{url}/redraw", timeout=20).json()["source"] == "raw"
        monkeypatch.setattr(signal, "_part", slowly)
        for what in ("redraw", "trace", "clip.sigmf-data"):
            read.clear()
            with socket.create_connection(("127.0.0.1", port)) as browser:
                browser.sendall(
                    f"GET /api/v1/items/{key}/{what} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
                )
                end = time.monotonic() + 10
                while len(read) < 3 and time.monotonic() < end:
                    time.sleep(0.01)
            time.sleep(0.5)
            stopped = len(read)
            time.sleep(0.5)
            assert 3 <= len(read) == stopped < 15, what  # of 60


def peak(work: Callable[[], httpx.Response]) -> tuple[httpx.Response, float]:
    """What a request gives, and the most memory that it took, in MB."""
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        return work(), (tracemalloc.get_traced_memory()[1] - before) / 1e6
    finally:
        tracemalloc.stop()


class Fine(Bench):
    """A set with only one level, of 52 million values: 200 rows and 4 columns of tiles."""

    high, across, there = 200, 4, 800  # "there" is how many of the tiles exist

    def spectrum(self, folder: Path) -> None:
        # Every other row is 20 dB stronger, and in the third column of tiles all is 10 dB up.
        plain = np.tile(np.array([[100], [140]], np.uint8), (128, 256))
        kinds = [zlib.compress((plain + more).astype(np.uint8).tobytes()) for more in (0, 20)]
        places = [(r, c) for r in range(self.high) for c in range(self.across)][: self.there]
        rows, bins = self.high * 256, self.across * 256
        self.huge = {
            "levels": [
                {
                    "bins": bins,
                    "rows": rows,
                    "bin_hz": RATE / bins,
                    "row_seconds": 60 / rows,
                    "planes": ["mean"],
                }
            ],
            "tiles": [
                [0, "mean", r, c, len(kinds[0]) * (c == 2), len(kinds[c == 2]), 256]
                for r, c in places
            ],
            "tile_digests": [hashlib.sha256(kinds[c == 2]).hexdigest()[:32] for _, c in places],
        }
        super().spectrum(folder)
        (folder / "tiles.bin").write_bytes(b"".join(kinds))


@pytest.mark.parametrize("what", ["redraw", "trace"])
def test_a_stored_spectrum_that_is_too_large_is_joined(shelf: Shelf, what: str) -> None:
    fine = Fine(shelf.world, shelf.root)
    fine.load(message(20))
    fine.set()
    fine.get(f"/recordings/{fine.recording().hex}/spectrum")  # the index is known from here on
    band = {"low": CENTRE - RATE // 2, "high": CENTRE + RATE // 2} if what == "redraw" else {}
    reply, most = peak(lambda: fine.stretch(what, CENTRE, 0, 60, **band))
    said, levels = picture(reply)
    assert most < 40  # all of its values would be 52 MB, or 13 MB for the band of a trace
    assert levels.size <= signal.MOST_CELLS // 2
    assert (said["source"], codes(reply)) == ("stored", ["other"])
    assert said["joined"] == {"rows": 50, "columns": 1}
    assert said["rows"] == 1024
    # The true resolution: 50 rows of 60/51200 s.
    assert said["row_seconds"] == said["resolution_seconds"] == pytest.approx(60 / 1024)
    assert said["first_row_second"] == pytest.approx(30 / 1024)
    assert (said["first"], said["samples"]) == (0, 60 * RATE)
    # The mean of the power, and not of the levels: 20 dB stronger half of the time is 17 dB more.
    freq = said["low_hz"] + np.arange(said["columns"]) * said["bin_hz"]
    third = (freq >= CENTRE) & (freq < CENTRE + RATE / 4)
    mean = -100 + 10 * math.log10((1 + 100) / 2)
    assert third.any() and not third.all()
    assert levels[:, third] == pytest.approx(mean + 10, abs=0.25)
    assert levels[:, ~third] == pytest.approx(mean, abs=0.25)


def test_columns_are_joined_too(shelf: Shelf) -> None:
    fine = Fine(shelf.world, shelf.root)
    fine.high, fine.across, fine.there = 4, 200, 800
    fine.load(message(20))
    fine.set()
    band = {"low": CENTRE - RATE // 2, "high": CENTRE + RATE // 2}
    fine.get(f"/recordings/{fine.recording().hex}/spectrum")
    reply, most = peak(lambda: fine.stretch("redraw", CENTRE, 0, 60, **band))
    said, levels = picture(reply)
    assert most < 40
    assert said["joined"] == {"rows": 1, "columns": 50}
    each = RATE / 51_200
    assert said["bin_hz"] == said["resolution_hz"] == pytest.approx(50 * each)
    assert said["low_hz"] == pytest.approx(CENTRE - RATE / 2 + 24.5 * each)
    # The strong tile has columns 512 to 767, so it fills the joined ones from 11 to 14.
    strong = levels.mean(0) > levels.mean() + 5
    assert np.flatnonzero(strong).tolist() == [10, 11, 12, 13, 14, 15]
    assert levels[1, 12] - levels[0, 12] == 20


def test_a_joined_spectrum_has_a_time_limit(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    fine = Fine(shelf.world, shelf.root)
    fine.load(message(20))
    fine.set()
    monkeypatch.setattr(signal, "_JOIN_SECONDS", 0.02)
    place = {"frequency": CENTRE, "first": 0, "samples": 60 * RATE}
    for what in ("redraw", "trace"):
        reply = fine.get(f"/recordings/{fine.recording().hex}/{what}", 400, **place)
        assert fine.failed(reply) == "too_much"
    assert fine.stretch("redraw", CENTRE, 20, 0.2).json()["source"] == "stored"


@pytest.mark.parametrize(("high", "across"), [(1 << 22, 4), (4, 1 << 20), (1 << 22, 1 << 12)])
def test_an_index_that_claims_a_huge_shape(shelf: Shelf, high: int, across: int) -> None:
    fine = Fine(shelf.world, shelf.root)
    # Making the list of places itself would be too much here.
    places, Fine.high, Fine.across = (Fine.high, Fine.across), 2, 4
    try:
        fine.there = 8
        real = Bench.spectrum

        def wide(self: Bench, folder: Path) -> None:
            assert self.huge
            level = self.huge["levels"][0]
            level |= {"bins": across * 256, "rows": high * 256}
            level |= {"bin_hz": RATE / level["bins"], "row_seconds": 60 / level["rows"]}
            real(self, folder)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Bench, "spectrum", wide)
            fine.load(message(20))
            fine.set()
    finally:
        Fine.high, Fine.across = places
    # Start the viewer outside tracemalloc, as in the largest-index test.
    # No HTTP request warms the index before measuring the first projection.
    fine.world.browser()
    band = {"low": CENTRE - RATE // 2, "high": CENTRE + RATE // 2}
    for what, more in (("redraw", band), ("trace", {})):
        ask = lambda what=what, more=more: fine.stretch(what, CENTRE, 0, 60, **more)
        reply, most = peak(ask)
        print(f"inconsistent index {what} {most:.3f} MB")
        assert (reply.json()["source"], codes(reply)) == (None, ["other", "bad_format"])
        assert most < 5


def test_an_index_without_levels(shelf: Shelf) -> None:
    bench = Bench(shelf.world, shelf.root)
    bench.huge = {"levels": [], "tiles": [], "tile_digests": []}
    bench.load(message(20))
    bench.set()
    reply = bench.stretch("redraw", CENTRE, 20, 1)
    assert (reply.json()["source"], codes(reply)) == (None, ["other", "bad_format"])


def test_the_largest_index_has_a_bound(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    # Decode the whole index, even when JSON decoding alone takes longer than
    # the storage deadline. Only the storage clock stands still for this memory
    # test. test_a_share_that_hangs checks the deadline with the real clock.
    monkeypatch.setattr(signal.files, "time", SimpleNamespace(monotonic=lambda: 0.0))
    fine = Fine(shelf.world, shelf.root)
    fine.high, fine.across, fine.there = 60_000, 4, 180_000
    fine.load(message(20))
    fine.set()
    path = f"/recordings/{fine.recording().hex}/spectrum"
    began = time.monotonic()
    fine.get(path)
    print(f"index read in {time.monotonic() - began:.1f} s")
    fine.world.clients.pop().__exit__(None, None, None)  # the next viewer reads a cold index
    fine.world.browser()  # open the pool before tracemalloc so startup cannot hit PoolTimeout
    _, most = peak(lambda: fine.get(path))
    print(f"largest index {most:.0f} MB")
    assert most < 300


def test_what_is_kept_has_a_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signal, "_KEPT_PLACES", 10)
    kept: OrderedDict[str, tuple[int, ...]] = OrderedDict()
    for name, size in (("a", 4), ("b", 4), ("c", 4)):
        signal._keep(kept, name, (0,) * size, 16, len)
    assert list(kept) == ["b", "c"]
    signal._keep(kept, "large", (0,) * 50, 16, len)  # one always stays, or nothing could be shown
    assert list(kept) == ["large"]


@pytest.mark.parametrize("what", ["redraw", "trace"])
def test_a_clip_of_too_many_seconds(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    bench.load(message(20))
    bench.set(Cut(18, 6))
    monkeypatch.setattr(signal, "_MOST_FRAMES", 5)
    said = bench.of(what, CENTRE, 20)
    assert (said.json()["source"], codes(said)) == ("stored", ["bad_format"])


@pytest.mark.parametrize(
    ("offset", "first", "count"),
    [(0, 0, 41), (-821, 731, 19), (731, 83, 170123), (-371, 12_345_678, 711111)],
)
def test_mixer_matches_the_absolute_sample_phase(offset: int, first: int, count: int) -> None:
    """A repeated float32 cycle alone would drift by one bit near rounding boundaries."""
    rate = 32000
    samples = np.ones(count, np.complex64)
    signal._mix(samples, first, offset, rate, lambda: None)
    phase = (offset / rate) * np.arange(first, first + count, dtype=np.float64)
    expected = np.exp(2j * np.pi * np.remainder(phase, 1)).astype(np.complex64)
    np.testing.assert_array_equal(samples, expected)


@pytest.mark.parametrize(("size", "width"), [(7, 16000), (8, 16000), (1331, 6300.5), (4096, 125)])
def test_channel_filter_matches_both_sides_of_the_spectrum(size: int, width: float) -> None:
    bins = np.ones(size, np.complex64)
    signal._filter_channel(bins, 16000, width)
    hz = np.abs(np.fft.fftfreq(size, 1 / 16000))
    slope = np.clip((hz / (width / 2) - 0.8) / 0.2, 0, 1)
    expected = (0.5 + 0.5 * np.cos(np.pi * slope)).astype(np.float32)
    np.testing.assert_array_equal(bins, expected)


def test_long_off_centre_measurement_keeps_the_recording_clock(bench: Bench) -> None:
    """Keep both plots within the space of five complex64 buffers, including FFT scratch."""
    bench.load(message(20))
    rate = 64_000
    bench.set(Cut(0, 50, centre=CENTRE + 1731, rate=rate, width=40000, wave=tone(-831, -20)))
    reply, most = peak(lambda: bench.of("measure", CENTRE, 20))
    trace = reply.json()["trace"]
    assert (trace["first"], trace["samples"], trace["points"]) == (0, 50 * RATE, 4096)
    assert trace["first_point_second"] == 25 / 4096
    assert trace["point_seconds"] == trace["resolution_seconds"] == 50 / 4096
    assert trace["frequency_hz"][1:-1] == pytest.approx([CENTRE + 900] * 4094, abs=0.1)
    assert most < 128


def test_the_largest_trace_and_picture_have_a_bound(bench: Bench) -> None:
    rate = 1_000_000
    bench.load(message(20))
    bench.set(Cut(0, 60, width=800_000.0, rate=rate, wave=tone(rate / 100, -20)))
    part = {"first": 0, "samples": 4 * RATE}  # 4 million samples of the clip
    assert bench.of("trace", CENTRE, 20, **part).json()["source"] == "raw"
    _, traced = peak(lambda: bench.of("trace", CENTRE, 20, **part, points=4096))
    _, drawn = peak(lambda: bench.of("redraw", CENTRE, 20, size=2048, average=29))
    print(f"trace {traced:.0f} MB, picture {drawn:.0f} MB")
    assert traced < 400
    assert drawn < 100


def test_large_requests_leave_room_for_the_rest(bench: Bench) -> None:
    """A minute of a very wide clip, asked for many times at once with much overlap."""
    rate = 1_000_000
    bench.load(message(20))
    bench.set(Cut(0, 60, width=800_000.0, rate=rate, wave=tone(rate / 100, -20)))
    key = bench.keys[f"{CENTRE} 20"]
    with (
        _serving(create_app(bench.world.settings)) as port,
        httpx.Client(base_url=f"http://127.0.0.1:{port}/api/v1", timeout=120) as client,
    ):
        client.get(f"/items/{key}/redraw?first=0&samples=96000")  # the first reading of the file
        ask = lambda more: client.get(f"/items/{key}/{more}")
        assert picture(ask("redraw"))[0]["settings"]["overlap"] == 0  # half would be too much
        for much in ("redraw?overlap=0.9", "redraw?average=1&size=1024&overlap=0", "trace"):
            assert ask(much).json()["error"]["code"] == "too_much"
        path = f"/recordings/{bench.recording().hex}/spectrum/0/mean/1/2"
        tracemalloc.start()
        try:
            with ThreadPoolExecutor(12) as pool:
                large = [pool.submit(ask, "redraw?overlap=0&size=4096") for _ in range(12)]
                slowest, busy = 0.0, 0
                while not all(one.done() for one in large):
                    began = time.monotonic()
                    for other in ("/search?limit=5", path):
                        assert client.get(other).status_code == 200
                    slowest = max(slowest, time.monotonic() - began)
                    busy += 1
            most = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    replies = [one.result() for one in large]
    done = [reply for reply in replies if reply.status_code == 200]
    assert done and all(picture(reply)[0]["columns"] > 3000 for reply in done)
    assert {reply.json()["error"]["code"] for reply in replies if reply not in done} <= {
        "signal_busy"
    }
    assert busy > 3
    assert slowest < 2
    assert most < 400e6  # one of them holds 480 MB of samples if it is read at once
    assert not [one for one in threading.enumerate() if one.name == "viewer-files"]

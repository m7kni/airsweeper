"""Download generated tones without playing them. Compare the old page's joined MP3."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from playwright.sync_api import Page

from airsweeper import listen_enhance, listen_store
from airsweeper.catalogue import Catalogue
from airsweeper.config import Web
from airsweeper.storage import Folder
from tests.viewer.data import Recording, calls
from tools.check_recording_calls import serve
from tools.viewer.check_calls import keys, load
from tools.viewer.check_player import show, tone, until
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

SOUND = True
COPIES = True
NAMES = ("ex-first.mp3", "ex-middle.mp3", "ex-last.mp3")


def _begin(page: Page, viewer: Viewer) -> tuple[Recording, str]:
    assert viewer.audio and viewer.copies
    made = Recording("joined", "EX-Receiver", calls.SIX, calls.CHANNEL)
    for i in (2, 0, 1):  # insertion order must not matter
        made.add("calls", "nfm", (0, 1.5, 5)[i], 8, seconds=1, file=NAMES[i], status="audio")
        path = viewer.audio / NAMES[i]
        tone(path, 1, pitch=300 + i * 100)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        copy = listen_enhance._copy_path(Path(listen_enhance.SHA256, digest), viewer.copies)
        tone(copy, 1, pitch=600 + i * 100)
        copy.chmod(0o600)
        shutil.copyfile(copy, path.with_suffix(".listening.mp3"))
    load(viewer, made)
    item = keys(viewer)[NAMES[1]]
    prepare(viewer)
    page.clock.set_fixed_time(calls.DAY)
    show(page, viewer, item)
    return made, item


def _tones(mp3: bytes, expected: tuple[int, int, int]) -> None:
    decoded = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-ar", "8000", "-f", "s16le", "pipe:1"],
        input=mp3,
        capture_output=True,
        check=True,
        timeout=15,
    )
    sound = np.frombuffer(decoded.stdout, dtype="<i2")
    # Ignore MP3 frame padding at the ends. Measure each tone and the two gaps between them.
    audible = np.flatnonzero(np.abs(sound) > 5000)  # well above MP3 pre-echo
    first, middle, last = np.split(audible, np.flatnonzero(np.diff(audible) > 800) + 1)
    assert all(0.98 < (part[-1] - part[0]) / 8000 < 1.02 for part in (first, middle, last))
    # Each encoded 8 kHz input can retain a frame of padding (576 samples).
    assert 0.49 < (middle[0] - first[-1]) / 8000 < 0.59
    assert 0.99 < (last[0] - middle[-1]) / 8000 < 1.09
    assert abs((last[0] - middle[0]) - (middle[0] - first[0]) - 4000) < 20, (
        first[0],
        middle[0],
        last[0],
    )
    for at, hz in zip((0.3, 1.8, 3.8), expected, strict=True):
        start = round(at * 8000)
        assert np.abs(np.fft.rfft(sound[start : start + 3200])).argmax() * 2.5 == hz
    for at in (1.25, 2.8, 3.3):
        start = round(at * 8000)
        assert np.abs(sound[start : start + 400]).max() < 50


def _download(page: Page, version: str, *, keyboard: bool = False) -> bytes:
    with page.expect_download(timeout=15000) as saved:
        if keyboard:
            page.keyboard.press("Enter")
        else:
            page.get_by_role("button", name=f"Download {version}").click()
    assert saved.value.suggested_filename == f"conversation-{version}.mp3"
    return saved.value.path().read_bytes()


def check(page: Page, viewer: Viewer) -> None:
    made, item = _begin(page, viewer)
    assert viewer.audio and viewer.copies
    with TemporaryDirectory() as work:
        folder = Path(work)
        with listen_store.run(folder / "old.db", {}) as (db, run):
            listen_store.insert(db, run, viewer.audio, made.rows, made.source)
        legacy = Folder(folder)
        legacy.make()
        Catalogue(legacy.catalogue).close()
        web = Web(conversation_database="old.db", conversation_audio=str(viewer.audio))
        browser = page.context.browser
        assert browser
        with serve(legacy, web) as url, browser.new_context(color_scheme=viewer.theme) as context:
            old = context.new_page()
            old.add_init_script("HTMLMediaElement.prototype.play = async () => {}")
            old.goto(url + "#/conversations")
            player = old.locator('audio[aria-label="Play conversation"]')
            player.wait_for()
            cleaned = player.evaluate("node => node.src")
            old.get_by_role("button", name="Play original").click()
            original = player.evaluate("node => node.src")
            for version, pitches, source in (
                ("original", (300, 400, 500), original),
                ("cleaned", (600, 700, 800), cleaned),
            ):
                data = _download(page, version)
                _tones(data, pitches)
                assert data == old.request.get(source).body()

            # The old page silently mixes versions. The viewer must not send even the first turn.
            last = viewer.audio / NAMES[-1]
            last.with_suffix(".listening.mp3").unlink()
            digest = hashlib.sha256(last.read_bytes()).hexdigest()
            listen_enhance._copy_path(Path(listen_enhance.SHA256, digest), viewer.copies).unlink()
            _tones(old.request.get(cleaned).body(), (600, 700, 500))
    path = f"/api/v1/items/{item}/conversation/audio"
    viewer.expected.add(f"404 for {path}")
    with page.expect_response(lambda r: path in r.url) as missing:
        page.get_by_role("button", name="Download cleaned").click()
    assert missing.value.status == 404 and missing.value.json()["error"]["code"] == "not_cleaned"
    until(
        page,
        "msg => document.querySelector('.conversation [role=status]').textContent === msg",
        arg=missing.value.json()["error"]["message"],
    )
    endpoint = viewer.url.rstrip("/") + path
    for query in ("", "?copy=other", "?copy=cleaned&copy=original"):
        reply = page.request.get(endpoint + query)
        assert reply.status == 400 and reply.json()["error"]["code"] == "bad_copy"
    last.write_bytes(b"not an MP3")
    reply = page.request.get(endpoint + "?copy=original")
    assert reply.status == 503 and reply.json()["error"]["code"] == "join_failed"
    last.unlink()
    reply = page.request.get(endpoint + "?copy=original")
    assert reply.status == 404 and reply.json()["error"]["code"] == "file_missing"
    viewer.pg.execute(
        "UPDATE event SET encrypted=true WHERE event_key=%s", (keys(viewer)[NAMES[-1]],)
    )
    for copy in ("original", "cleaned"):
        reply = page.request.get(endpoint + f"?copy={copy}")
        assert reply.status == 403 and reply.json()["error"]["code"] == "encrypted"


def keyboard(page: Page, viewer: Viewer) -> None:
    _begin(page, viewer)
    viewer.tab_to(page, page.get_by_role("button", name="Download original"), most=300)
    _tones(_download(page, "original", keyboard=True), (300, 400, 500))

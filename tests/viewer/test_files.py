"""Stored audio through HTTP and a real database. Every file, name and byte is invented."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tracemalloc
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from airsweeper import cli, listen, listen_enhance, listen_search, listen_store
from airsweeper.config import ConfigError
from airsweeper.viewer import create_app, files
from airsweeper.viewer.api import media
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import HANDLERS
from tests.viewer.test_app import _serving, settings

pytest_plugins = ["tests.test_listen_search"]

STORED = "/invented/results"
PLAN = "ab" * 32
SOUND = bytes(range(256)) * 40
SETTINGS = f"""
[viewer.roots.audio]
prefix = "{STORED}"
folder = "share"
[viewer.roots.older_audio]
prefix = "{STORED}/older"
folder = "older"
"""


class Shop:
    """A database with one call for each case, the folders, and a running viewer."""

    def __init__(self, pg, base: Path, url: str) -> None:
        self.pg, self.base = pg, base
        self.http = httpx.Client(base_url=url, timeout=20)
        self.origin = url
        self.count = 0

    def call(self, path: str | None, mode: str = "dmr", recording: str = "one", **row) -> str:
        """Load a call the way the importer does, then say where its audio was stored."""
        self.count += 1
        store = self.base / f"{self.count}.db"
        source: dict = {"path": f"/invented/{self.count}.iq", "uid": f"{recording} {self.count}"}
        source |= {"start": "2025-01-01T00:00:00Z", "seconds": 60, "hz": 100_000_000, "fs": 48_000}
        row = {"utc": "2025-01-01T00:00:01Z", "status": "audio", "seconds": 1, **row}
        row |= {"mode": mode, "sample_offset": self.count, "frequency_hz": 100_000_000}
        with listen_store.run(store, {}) as (db, run):
            listen_store.insert(db, run, Path("/invented/none"), [("calls", row)], source)
        listen_search.sync(self.pg, store)
        [(event, key)] = self.pg.execute(
            "SELECT id,event_key FROM radio.event ORDER BY id DESC LIMIT 1"
        ).fetchall()
        self.pg.execute("UPDATE radio.call SET mp3=%s WHERE event_id=%s", (path, event))
        return key

    def sealed(self, number: int, name: str = "call.mp3", data: bytes = SOUND) -> str:
        """One harvest result with its manifest. Gives the stored path of its audio."""
        folder = self.base / "share" / PLAN / str(number) / "1"
        (folder / "audio").mkdir(parents=True)
        (folder / "audio" / name).write_bytes(data)
        listed = {"files": {f"audio/{name}": hashlib.sha256(data).hexdigest()}}
        (folder / "manifest.json").write_text(json.dumps(listed))
        return f"{STORED}/{PLAN}/{number}/1/audio/{name}"

    def local(self, stored: str) -> Path:
        return self.base / "share" / stored.removeprefix(STORED + "/")

    def get(self, key: str, more: str = "", **headers: str) -> httpx.Response:
        reply = self.http.get(f"/api/v1/items/{key}/audio{more}", headers=headers)
        self.no_path(reply)
        return reply

    def clean(self, key: str) -> httpx.Response:
        reply = self.http.post(
            f"/api/v1/items/{key}/audio/cleaned", json={}, headers={"origin": self.origin}
        )
        self.no_path(reply)
        return reply

    def no_path(self, reply: httpx.Response) -> None:
        said = f"{reply.headers} {reply.text if 'json' in reply.headers['content-type'] else ''}"
        for private in ("/invented", str(self.base), PLAN, ".mp3"):
            assert private not in said, private

    def refused(self, key: str) -> tuple[int, str]:
        """The status and the reason. The state must give the same reason as the audio."""
        reply = self.get(key)
        assert not reply.content.startswith(SOUND[:16])
        code = reply.json()["error"]["code"]
        assert self.get(key, "/state").json()["original"]["state"] == code
        return reply.status_code, code


@pytest.fixture
def shop(postgres, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> Iterator[Shop]:
    yield from _shop(postgres, tmp_path, caplog, SETTINGS)


def _shop(postgres, base: Path, caplog, text: str) -> Iterator[Shop]:
    pg, dsn = postgres
    listen_search.initialise(pg)
    (base / "share").mkdir(exist_ok=True)
    (base / "older").mkdir(exist_ok=True)
    (base / "older" / "old.mp3").write_bytes(SOUND)
    caplog.set_level(logging.DEBUG)
    for client in ("httpx", "httpcore"):  # the test's own side
        caplog.set_level(logging.WARNING, client)
    with _serving(create_app(settings(base, text, dsn.read_text()))) as port:
        made = Shop(pg, base, f"http://127.0.0.1:{port}")
        yield made
    for record in caplog.records:
        text = record.getMessage() + str(record.exc_info or "")
        assert "/invented" not in text and str(base) not in text


def test_every_voice_type_is_named() -> None:
    """A voice type that a reader learns must be added here on purpose."""
    groups = cli._LISTEN_MODE_GROUPS
    modes = {*groups["analogue voice"], *groups["digital voice"]}
    assert {listen.MODES.get(mode, mode) for mode in modes} == files.AUDIBLE


def test_a_wrong_cleaner_setting(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cleaner"):
        settings(tmp_path, "cleaner = ['python']")


def test_play_and_seek(shop: Shop) -> None:
    key = shop.call(shop.sealed(1))
    whole = shop.get(key)
    assert (whole.status_code, whole.content) == (200, SOUND)
    assert whole.headers["content-type"] == "audio/mpeg"
    assert whole.headers["accept-ranges"] == "bytes"
    assert shop.get(key[:32]).content == SOUND
    assert shop.get(key, "/state").json() == {
        "original": {
            "state": "available",
            "checked": True,
            "bytes": len(SOUND),
            "etag": whole.headers["etag"],
        },
        "cleaned": shop.get(key, "/state").json()["cleaned"],
    }

    size = len(SOUND)
    for asked, start, stop in (
        ("bytes=0-", 0, size),
        ("bytes=300-399", 300, 400),
        ("bytes=10200-99999", 10200, size),
        ("bytes=-5", size - 5, size),
    ):
        part = shop.get(key, range=asked)
        assert (part.status_code, part.content) == (206, SOUND[start:stop])
        assert part.headers["content-range"] == f"bytes {start}-{stop - 1}/{size}"
    after = shop.get(key, range=f"bytes={size}-")
    assert (after.status_code, after.headers["content-range"]) == (416, f"bytes */{size}")
    for ignored in ("bytes=5-1", "bytes=-", "bytes=0-1,5-6", "items=0-1"):
        assert shop.get(key, range=ignored).status_code == 200
    tag = whole.headers["etag"]
    assert shop.get(key, **{"range": "bytes=0-1", "if-range": tag}).status_code == 206
    assert shop.get(key, **{"range": "bytes=0-1", "if-range": '"other"'}).content == SOUND
    head = shop.http.head(f"/api/v1/items/{key}/audio")
    assert (head.headers["content-length"], head.content) == (str(size), b"")

    old = shop.call(f"{STORED}/older/old.mp3")  # the longer prefix wins, and it has no manifest
    assert shop.get(old).content == SOUND
    assert shop.get(old, "/state").json()["original"]["checked"] is False


@pytest.fixture
def audio_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Starlette, Path, Path]:
    """Use the real route and store reader, with an invented row at the database boundary."""
    place = Path(PLAN, "1", "1", "audio", "call.mp3")
    path = tmp_path / "share" / place
    path.parent.mkdir(parents=True)
    path.write_bytes(SOUND)
    (tmp_path / "older").mkdir()
    (tmp_path / "older" / "call.mp3").write_bytes(SOUND)
    manifest = path.parent.parent / "manifest.json"
    manifest.write_text(
        json.dumps({"files": {"audio/call.mp3": hashlib.sha256(SOUND).hexdigest()}})
    )

    async def call(_files: files.Files, key: str, recording: str) -> files._Call:
        stored = Path("older", "call.mp3") if key == "old" else place
        return files._Call(key, recording, "nfm", f"{STORED}/{stored}")

    monkeypatch.setattr(files.Files, "_call", call)
    monkeypatch.setattr(files, "CHUNK", 4096)
    app = Starlette(routes=media.routes, exception_handlers=HANDLERS)
    app.state.files = files.Files(settings(tmp_path, SETTINGS), Database("dbname=invented"))
    return app, path, manifest


def test_playback_head_and_seek_bound_payload_reads(
    audio_route: tuple[Starlette, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, path, manifest = audio_route
    old = path.parents[5] / "older" / "call.mp3"
    inodes = {path.stat().st_ino, old.stat().st_ino}
    reads: list[int] = []

    def watch(read: Callable[..., bytes]) -> Callable[..., bytes]:
        def count(fd: int, size: int, *args: int) -> bytes:
            part = read(fd, size, *args)
            if os.fstat(fd).st_ino in inodes:
                reads.append(len(part))
            return part

        return count

    monkeypatch.setattr(os, "read", watch(os.read))
    monkeypatch.setattr(os, "pread", watch(os.pread))
    url = "/items/clip/audio"
    tag = f'"{hashlib.sha256(SOUND).hexdigest()}"'
    with TestClient(app) as client:
        head = client.head(url, headers={"range": "bytes=300-306"})
        assert (head.status_code, head.content) == (200, b"")
        assert head.headers["content-length"] == str(len(SOUND))
        assert head.headers["etag"] == tag
        assert client.head("/items/old/audio").headers["content-length"] == str(len(SOUND))
        assert not reads, "HEAD read audio payload"

        asked = {"range": "bytes=300-306", "if-range": tag}
        first = client.get(url, headers=asked)
        assert (first.status_code, first.content) == (206, SOUND[300:307])
        assert max(reads) <= 4096
        reads.clear()
        warm = client.get(url, headers=asked)
        assert (warm.status_code, warm.content) == (206, SOUND[300:307])
        assert warm.headers["content-range"] == f"bytes 300-306/{len(SOUND)}"
        assert sum(reads) == 7, "seek reread bytes outside the verified range"

        # A changed manifest is checked even when audio has not changed.
        sealed = manifest.read_text()
        manifest.write_text(json.dumps({"files": {"audio/call.mp3": "0" * 64}}))
        assert client.get(url, headers=asked).json()["error"]["code"] == "file_changed"
        manifest.write_text(sealed)
        # A rewrite with the same size and mtime cannot reuse the old verification.
        version = path.stat()
        path.write_bytes(SOUND[::-1])
        os.utime(path, ns=(version.st_atime_ns, version.st_mtime_ns))
        response = client.get(url, headers=asked)
        assert (response.status_code, response.json()["error"]["code"]) == (409, "file_changed")


@pytest.mark.parametrize("fault", ["read", "send"])
def test_playback_releases_space_on_failure(
    audio_route: tuple[Starlette, Path, Path], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    app, path, _ = audio_route
    opened: list[int] = []
    past_first = False
    inode = path.stat().st_ino
    pread = os.pread

    def read(fd: int, size: int, offset: int) -> bytes:
        if os.fstat(fd).st_ino == inode:
            opened.append(fd)
            if fault == "read" and past_first:
                raise OSError("invented read error")
        return pread(fd, size, offset)

    async def broken(scope: Scope, receive: Receive, send: Send) -> None:
        scope["asgi"] = {"version": "3.0", "spec_version": "2.4"}

        async def downstream(message: Message) -> None:
            nonlocal past_first
            if message.get("more_body"):
                past_first = True
                if fault == "send":
                    raise OSError("invented disconnect")
            await send(message)

        await app(scope, receive, downstream)

    url = "/items/clip/audio"
    with TestClient(app) as client:
        assert client.get(url).content == SOUND  # keep the failure after the reply starts
    monkeypatch.setattr(os, "pread", read)
    monkeypatch.setattr(files, "MOST_HELD", 8192)
    expected = ClientDisconnect if fault == "send" else RuntimeError
    with TestClient(broken) as client, pytest.raises(expected):
        client.get(url)
    assert past_first, "reply did not start with a bounded memory reservation"
    assert opened
    assert files.Space._held == 0
    # File descriptor numbers may have been reused, but none still refers to this audio.
    for fd in set(opened):
        try:
            info = os.fstat(fd)
        except OSError:
            continue
        assert info.st_ino != inode

    past_first = False
    with TestClient(app) as client:
        assert client.get(url).content == SOUND


def test_who_may_be_heard(shop: Shop) -> None:
    """The file exists for each of these."""
    path = shop.sealed(1)
    assert shop.get(shop.call(path, "marine-fm")).content == SOUND
    encrypted = shop.call(path, encrypted="yes", status="encrypted-skip")
    assert shop.refused(encrypted) == (403, "encrypted")
    for copy in shop.get(encrypted, "/state").json().values():
        assert "bytes" not in copy and "etag" not in copy
    assert shop.refused(shop.call(path, encrypted="unknown")) == (403, "encrypted")
    assert shop.refused(shop.call(path, status="encrypted-skip")) == (403, "encrypted")
    assert shop.refused(shop.call(path, protected=True)) == (403, "encrypted")
    assert shop.refused(shop.call(path, decoded={"protected": True})) == (403, "encrypted")
    assert shop.get(shop.call(path, "broadcast-fm")).status_code == 200
    for mode in ("dab", "gsm", "acars", "ais", "new-type"):
        assert shop.refused(shop.call(path, mode)) == (403, "left_out"), mode
    assert shop.refused(shop.call(None)) == (404, "not_stored")

    key = shop.call(path)
    assert shop.get(key).status_code == 200
    shop.pg.execute("UPDATE radio.event SET kind='message' WHERE event_key=%s", (key,))
    assert shop.refused(key) == (404, "no_audio")
    shop.pg.execute("UPDATE radio.event SET kind='call',encrypted=true WHERE event_key=%s", (key,))
    assert shop.get(key, range="bytes=0-9").json()["error"]["code"] == "encrypted"
    assert shop.get(key, "?copy=cleaned").json()["error"]["code"] == "encrypted"
    assert shop.clean(key).json()["error"]["code"] == "encrypted"


def test_an_item_that_changes(shop: Shop) -> None:
    key = shop.call(shop.sealed(1))
    shop.pg.execute("UPDATE radio.call SET mp3=%s", (shop.sealed(2, data=b"second reading"),))
    assert shop.get(key).content == b"second reading"

    # The same key in a second recording, which a shared harvest allows.
    other = shop.call(shop.sealed(3, data=b"other receiver"))
    shop.pg.execute("DROP INDEX radio.event_uid")
    shop.pg.execute(
        "UPDATE radio.event SET uid=%s,event_key_bytes=decode(%s,'hex') WHERE event_key=%s",
        (key[:32], key, other),
    )
    for more in ("", "/state"):
        reply = shop.get(key, more)
        assert (reply.status_code, reply.json()["error"]["code"]) == (409, "several_items")
    uids = shop.pg.execute("SELECT uid FROM radio.recording ORDER BY id").fetchall()
    heard = [shop.get(key, f"?recording={uid.hex}").content for (uid,) in uids]
    assert heard == [b"second reading", b"other receiver"]

    shop.pg.execute("DELETE FROM radio.event")
    for more in ("", "/state"):
        reply = shop.get(key, more)
        assert (reply.status_code, reply.json()["error"]["code"]) == (404, "no_item")
    assert shop.get("..%2F..%2Fpasswd").json()["error"]["code"] == "not_found"
    assert shop.get("call.mp").json()["error"]["code"] == "bad_item"
    assert shop.get(key, "?recording=../x").json()["error"]["code"] == "bad_recording"
    assert shop.get(key, "?copy=../x").json()["error"]["code"] == "bad_copy"


def test_places_that_are_refused(shop: Shop) -> None:
    good = shop.sealed(1)
    outside = shop.base / "outside"
    shutil.copytree(shop.local(good).parent.parent, outside / "1")
    refused = (403, "file_refused")

    shop.sealed(2)
    link = shop.local(shop.sealed(3))
    link.unlink()
    link.symlink_to(outside / "1/audio/call.mp3")
    assert shop.refused(shop.call(f"{STORED}/{PLAN}/3/1/audio/call.mp3")) == refused
    (shop.base / "share" / PLAN / "4").symlink_to(outside)
    assert shop.refused(shop.call(f"{STORED}/{PLAN}/4/1/audio/call.mp3")) == refused
    (shop.base / "older" / "link.mp3").symlink_to("old.mp3")  # also a link that stays inside
    assert shop.refused(shop.call(f"{STORED}/older/link.mp3")) == refused

    for path in (
        f"{STORED}/../outside/1/audio/call.mp3",
        f"{STORED}/{PLAN}/1/1/audio/../audio/call.mp3",
        f"{STORED}/./{PLAN}/1/1/audio/call.mp3",
        f"{STORED}//{PLAN}/1/1/audio/call.mp3",
        f"{STORED}/{PLAN}/1/1/manifest.json",
    ):
        assert shop.refused(shop.call(path)) == refused, path
    for path in (str(outside / "1/audio/call.mp3"), f"{STORED}-other/call.mp3", "call.mp3"):
        assert shop.refused(shop.call(path)) == (404, "no_folder"), path

    pipe = shop.base / "share" / "pipe.mp3"
    os.mkfifo(pipe)
    assert shop.refused(shop.call(f"{STORED}/pipe.mp3")) == refused
    (shop.base / "share" / "folder.mp3").mkdir()
    assert shop.refused(shop.call(f"{STORED}/folder.mp3")) == refused


def test_reasons(shop: Shop) -> None:
    path = shop.sealed(1)
    key = shop.call(path)
    file = shop.local(path)
    result = file.parent.parent

    file.write_bytes(SOUND[::-1])
    assert shop.refused(key) == (409, "file_changed")
    manifest = (result / "manifest.json").read_text()
    for bad in ("{}", "[]", "not json", '{"files": {"audio/call.mp3": 5}}', '{"files": {}}'):
        (result / "manifest.json").write_text(bad)
        assert shop.refused(key) == (409, "file_changed"), bad
    (result / "manifest.json").unlink()
    assert shop.refused(key) == (409, "file_changed")
    (result / "manifest.json").write_text(manifest)

    if os.getuid():  # the root user can read everything
        file.chmod(0)
        assert shop.refused(key) == (500, "file_unreadable")
        file.chmod(0o600)
    file.unlink()
    assert shop.refused(key) == (404, "file_missing")
    shutil.rmtree(result)
    assert shop.refused(key) == (404, "folder_missing")
    health = lambda: shop.http.get("/api/v1/health").json()["files"]
    assert {name: root["state"] for name, root in health().items()} == {
        "audio": "available",
        "older_audio": "available",
    }

    # A share that is not mounted leaves an empty folder or none.
    shutil.rmtree(shop.base / "share" / PLAN)
    assert shop.refused(key) == (503, "storage_missing")
    assert health()["audio"]["state"] == "storage_missing"
    (shop.base / "share").rmdir()
    assert shop.refused(key) == (503, "storage_missing")
    assert shop.http.get("/readyz").status_code == 200


@contextmanager
def _silent_mount(folder: Path) -> Generator[None]:
    """A real mount whose server never answers, as when a network share goes away."""
    ours, theirs = socket.socketpair()
    program = shutil.which("fusermount3")
    if not program or not os.access("/dev/fuse", os.W_OK):
        pytest.skip("needs fusermount3 and /dev/fuse")
    made = subprocess.run(
        [program, "-o", "ro", "--", str(folder)],
        env={**os.environ, "_FUSE_COMMFD": str(theirs.fileno())},
        pass_fds=[theirs.fileno()],
        check=False,
        capture_output=True,
        timeout=20,
    )
    if made.returncode:
        pytest.skip("this machine does not allow a mount")
    _, [connection], _, _ = socket.recv_fds(ours, 16, 1)
    try:
        yield
    finally:
        os.close(connection)  # every waiting read now fails
        subprocess.run([program, "-u", "-z", "--", str(folder)], check=True, timeout=20)
        ours.close()
        theirs.close()


@contextmanager
def _blocked_open(folder: Path, patch: pytest.MonkeyPatch) -> Generator[None]:
    """The same for a machine without FUSE: opening the folder does not return."""
    answer = threading.Event()
    real: Callable = os.open

    def wait(path, *args, **kwargs):
        if path == folder:
            answer.wait(60)
        return real(path, *args, **kwargs)

    patch.setattr(os, "open", wait)
    try:
        yield
    finally:
        answer.set()
        patch.undo()


@pytest.mark.parametrize("kind", ["mount", "blocked"])
def test_a_share_that_hangs(shop: Shop, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    key = shop.call(shop.sealed(1))
    old = shop.call(f"{STORED}/older/old.mp3")
    share = shop.base / "share"
    hang = _silent_mount(share) if kind == "mount" else _blocked_open(share, monkeypatch)

    def timed(address: str) -> tuple[float, httpx.Response]:
        started = time.monotonic()
        reply = shop.http.get(address)
        return time.monotonic() - started, reply

    with hang, ThreadPoolExecutor(12) as pool:
        waiting = [pool.submit(timed, f"/api/v1/items/{key}/audio") for _ in range(12)]
        time.sleep(0.3)
        # The database and the other folder do not notice, although every thread of this one hangs.
        checks = [timed("/readyz") for _ in range(9)]
        assert {reply.status_code for _, reply in checks} == {200}
        assert sorted(seconds for seconds, _ in checks)[4] < 0.5
        assert timed(f"/api/v1/items/{old}/audio")[1].content == SOUND
        for seconds, reply in [future.result() for future in waiting]:
            assert reply.json()["error"]["code"] in ("storage_offline", "storage_busy")
            assert reply.json()["error"]["retry"] is True
            assert seconds < 2
        seconds, reply = timed(f"/api/v1/items/{key}/audio/state")
        assert (reply.json()["original"]["state"], seconds < 2) == ("storage_offline", True)
        seconds, reply = timed("/api/v1/health")
        found = {name: root["state"] for name, root in reply.json()["files"].items()}
        assert found == {"audio": "storage_offline", "older_audio": "available"}
        assert seconds < 2
        stuck = [t for t in threading.enumerate() if t.name == "viewer-files"]
        assert len(stuck) <= files.THREADS
    end = time.monotonic() + 10
    while shop.get(key).status_code != 200:  # the share is back, without a restart
        assert time.monotonic() < end
        time.sleep(0.1)


CLEANER = """#!{python}
# Stands in for a Python with the model packages. The rest is the real "listen enhance" program.
import os, runpy, sys, time
from types import SimpleNamespace
import numpy
def write(name, audio, rate, **_):
    open(name, "wb").write(b"clean " + audio.tobytes())
    open({log!r}, "a").write("made ")
    while os.path.exists({log!r} + ".wait"):
        time.sleep(0.05)
read = lambda stream, dtype: (numpy.frombuffer(stream.read(), "u1"), 8000)
sys.modules["soundfile"] = SimpleNamespace(read=read, write=write)
sys.modules["dpdfnet"] = SimpleNamespace(enhance=lambda audio, *_, **__: audio)
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


@pytest.fixture
def cleaner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The settings for a program that waits while the file "log.wait" exists."""
    program, log, copies = tmp_path / "python", tmp_path / "log", tmp_path / "copies"
    program.write_text(CLEANER.format(python=sys.executable, log=str(log)))
    program.chmod(0o700)
    (tmp_path / "model").write_bytes(b"model")
    monkeypatch.setattr(listen_enhance, "SIZE", 5)
    monkeypatch.setattr(listen_enhance, "SHA256", hashlib.sha256(b"model").hexdigest())
    copies.mkdir(mode=0o700)
    return "copies = 'copies'\ncleaner = ['python', 'model']" + SETTINGS


def test_the_cleaned_copy_is_made_once(
    postgres, tmp_path: Path, caplog: pytest.LogCaptureFixture, cleaner: str
) -> None:
    log, copies = tmp_path / "log", tmp_path / "copies"
    for shop in _shop(postgres, tmp_path, caplog, cleaner):
        path = shop.sealed(1)
        key = shop.call(path, "marine-fm")
        cleaned = lambda key=key, shop=shop: shop.get(key, "/state").json()["cleaned"]["state"]
        assert cleaned() == "not_made"
        assert shop.get(key, "?copy=cleaned").json()["error"]["code"] == "not_cleaned"
        with ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(shop.clean, [key] * 4))
        assert [r.json()["cleaned"]["state"] for r in replies] == ["available"] * 4
        assert log.read_text() == "made "
        assert shop.get(key).content == SOUND
        assert shop.get(key, "?copy=original").content == SOUND
        assert shop.get(key, "?copy=cleaned").content == b"clean " + SOUND
        state = shop.get(key, "/state").json()
        tag = state["cleaned"]["etag"]
        assert tag != state["original"]["etag"]
        assert all(r.json()["cleaned"]["etag"] == tag for r in replies)
        part = shop.get(key, "?copy=cleaned", range="bytes=0-4", **{"if-range": tag})
        assert part.headers["etag"] == tag
        assert (part.status_code, part.content) == (206, b"clean")
        assert len(list(copies.iterdir())) == 1

        # The same sound at another place keeps its copy. Other sound does not get it.
        shop.pg.execute("UPDATE radio.call SET mp3=%s", (shop.sealed(2),))
        assert cleaned() == "available"
        shop.pg.execute("UPDATE radio.call SET mp3=%s", (shop.sealed(3, data=b"other"),))
        assert cleaned() == "not_made"

        digital = shop.call(shop.sealed(4), "dmr")
        assert cleaned(digital) == "cleaning_not_for_type"
        assert shop.clean(digital).json()["error"]["code"] == "cleaning_not_for_type"
        (tmp_path / "model").write_bytes(b"wrong")
        assert shop.clean(key).json()["error"]["code"] == "cleaning_failed"
        copies.chmod(0o755)
        assert cleaned() == "copies_not_private"
        copies.chmod(0o700)
        shutil.rmtree(copies)
        assert cleaned() == "storage_missing"
        foreign = shop.http.post(f"/api/v1/items/{key}/audio/cleaned", json={})
        assert foreign.json()["error"]["code"] == "foreign_origin"
        assert log.read_text() == "made "


def _until(true: Callable[[], object], seconds: float = 10) -> None:
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "gave up waiting"
        time.sleep(0.05)


def test_a_queue_for_cleaning_holds_no_audio(
    postgres, tmp_path: Path, caplog: pytest.LogCaptureFixture, cleaner: str
) -> None:
    size = 8 << 20
    log, wait = tmp_path / "log", tmp_path / "log.wait"
    wait.touch()
    for shop in _shop(postgres, tmp_path, caplog, cleaner):
        paths = [shop.sealed(i, data=bytes([i]) * size) for i in range(1, 7)]
        keys = [shop.call(path, "nfm") for path in paths]
        with ThreadPoolExecutor(20) as pool:
            tracemalloc.start()
            try:
                running = pool.submit(shop.clean, keys[0])
                _until(log.exists)
                before = tracemalloc.get_traced_memory()[0]
                same = [pool.submit(shop.clean, key) for key in (keys[0], keys[0][:32]) * 3]
                queued = [pool.submit(shop.clean, key) for key in keys[1:4]]
                time.sleep(1.5)
                assert tracemalloc.get_traced_memory()[0] - before < size
            finally:
                tracemalloc.stop()
                wait.unlink(missing_ok=True)
            replies = [job.result() for job in (running, *same, *queued)]
        assert {r.json()["cleaned"]["state"] for r in replies} == {"available"}
        assert log.read_text() == "made " * 4

        # Past the limit the answer comes at once, and the place is free again afterwards.
        wait.touch()
        more = [shop.call(shop.sealed(i, data=bytes([i]) * 9), "nfm") for i in range(11, 16)]
        with ThreadPoolExecutor(20) as pool:
            try:
                queued = [pool.submit(shop.clean, key) for key in more[:4]]
                _until(lambda: log.read_text() == "made " * 5)
                time.sleep(0.5)
                error = shop.clean(more[4]).json()["error"]
                assert (error["code"], error["retry"]) == ("cleaning_busy", True)
                # The calls become encrypted while three of them wait.
                shop.pg.execute("UPDATE radio.event SET encrypted=true")
            finally:
                wait.unlink(missing_ok=True)
            replies = [job.result().json() for job in queued]
        assert log.read_text() == "made " * 5
        assert sum("error" in r and r["error"]["code"] == "encrypted" for r in replies) == 3
        shop.pg.execute("UPDATE radio.event SET encrypted=false")
        assert shop.clean(more[4]).json()["cleaned"]["state"] == "available"


def test_slow_players_cannot_fill_the_memory(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    size = 16 << 20  # more than the sockets hold
    piece = 256 << 10
    monkeypatch.setattr(files, "CHUNK", piece)
    monkeypatch.setattr(files, "MOST_HELD", 4 * piece)  # two streams, each with at most two chunks
    key = shop.call(shop.sealed(1, data=b"x" * size))
    address = httpx.URL(shop.origin)
    asked = f"GET /api/v1/items/{key}/audio HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
    players = [socket.create_connection((address.host, address.port or 80)) for _ in range(2)]
    try:
        for player in players:
            player.sendall(asked)
            assert player.recv(12) == b"HTTP/1.1 200"
        reply = shop.get(key)
        assert (reply.status_code, reply.json()["error"]["code"]) == (503, "audio_busy")
        assert shop.get(key, "/state").json()["original"]["state"] == "available"
    finally:
        for player in players:
            player.close()
    _until(lambda: shop.get(key).status_code == 200)
    for _ in range(5):  # a finished or failed reply gives its space back
        assert shop.get(key).content == b"x" * size


def test_copies_inside_a_linked_folder(
    postgres, tmp_path: Path, caplog: pytest.LogCaptureFixture, cleaner: str
) -> None:
    real, other = tmp_path / "real", tmp_path / "other"
    other.mkdir()
    (real / "copies").mkdir(parents=True, mode=0o700)
    (tmp_path / "share").symlink_to(real)
    inside = cleaner.replace("'copies'", "'real/copies'")
    with pytest.raises(ConfigError, match=r"copies.*roots\.audio"):
        settings(tmp_path, inside)
    around = "copies = '.'" + SETTINGS
    with pytest.raises(ConfigError, match="separate"):
        settings(tmp_path, around)

    # The link is moved after the start.
    (tmp_path / "share").unlink()
    (tmp_path / "share").symlink_to(other)
    for shop in _shop(postgres, tmp_path, caplog, inside):
        key = shop.call(f"{STORED}/older/old.mp3", "nfm")
        assert shop.get(key, "/state").json()["cleaned"]["state"] == "not_made"
        (tmp_path / "share").unlink()
        (tmp_path / "share").symlink_to(real)
        assert shop.get(key, "/state").json()["cleaned"]["state"] == "copies_not_private"
        assert shop.clean(key).json()["error"]["code"] == "copies_not_private"
        assert not list((real / "copies").iterdir())


def test_a_silent_share_does_not_stop_the_start(tmp_path: Path) -> None:
    (tmp_path / "share").mkdir()
    with _silent_mount(tmp_path / "share"):
        started = time.monotonic()
        settings(tmp_path, "copies = 'copies'" + SETTINGS.replace('"share"', '"share/below"'))
        assert time.monotonic() - started < 3

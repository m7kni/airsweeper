"""Can the media folders be read, and can the folder for copies be written?"""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import Future
from datetime import UTC, datetime
from pathlib import Path

from airsweeper.viewer.paging import stamp
from airsweeper.viewer.settings import Settings

SECONDS = 1.5  # a file share that takes longer counts as offline
_looking: dict[tuple[Path, bool], Future[bool]] = {}


def _usable(folder: Path, writable: bool) -> bool:
    if writable:
        return folder.is_dir() and os.access(folder, os.W_OK | os.X_OK)
    # The place where an absent share would be mounted is an empty folder.
    with os.scandir(folder) as entries:
        return any(True for _ in entries)


def _look(key: tuple[Path, bool], found: Future[bool]) -> None:
    try:
        usable = _usable(*key)
    except OSError:
        usable = False
    del _looking[key]
    found.set_result(usable)


async def _state(folder: Path, writable: bool) -> dict[str, str]:
    # A share that stopped answering holds its thread for good. So there is one thread for each
    # folder however often somebody asks, and it never keeps the process from ending.
    key = (folder, writable)
    if (found := _looking.get(key)) is None:
        found = _looking[key] = Future()
        threading.Thread(target=_look, args=(key, found), daemon=True).start()
    done, _ = await asyncio.wait([asyncio.wrap_future(found)], timeout=SECONDS)
    usable = any(answer.result() for answer in done)
    return {"state": "available" if usable else "offline", "checked": stamp(datetime.now(UTC))}


async def report(settings: Settings) -> dict[str, dict[str, str]]:
    """The state of every folder in the settings. No reply holds a path."""
    folders = {name: (root.folder, False) for name, root in settings.roots.items()}
    if settings.copies:
        folders["copies"] = (settings.copies, True)
    states = await asyncio.gather(*(_state(*folder) for folder in folders.values()))
    return dict(zip(folders, states, strict=True))

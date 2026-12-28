"""A frozen shared page can seed another private release."""

import json
import sqlite3
import subprocess
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from airsweeper.config import Config, Web
from airsweeper.storage import Folder
from airsweeper.web import create_app
from tests.test_shared_publication import PLAN, _attempt
from tests.test_shared_transcripts import shared_fixture
from tests.test_web_feed_receptions import _items


@pytest.mark.parametrize("extra", [False, True], ids=["legacy", "with-new-recording"])
def test_reseed_shared_page(tmp_path, extra):
    command, page, _, _ = shared_fixture(tmp_path, release=True)
    if extra:
        index = tmp_path / "index.json"
        jobs = json.loads(index.read_text())
        layer = {
            "plan": PLAN,
            "artifact": 1,
            "legacy": None,
            "digest": _attempt(tmp_path / "results", 2, 1),
            "readers": ["dmr"],
        }
        jobs["recordings"].append({"ordinal": 2, "legacy": None, "layers": [layer]})
        index.write_text(json.dumps(jobs))

    subprocess.run(command, check=True, timeout=20)
    frozen = tmp_path / "frozen.db"
    page.rename(frozen)
    with closing(sqlite3.connect(frozen)) as db, db:
        db.execute("UPDATE documents SET text='edited fixture' WHERE text='quartz seed'")
        calls = db.execute("SELECT event_key,mp3 FROM calls ORDER BY id").fetchall()
    before = frozen.read_bytes()
    subprocess.run([*command[:-1], str(frozen)], check=True, timeout=20)
    assert frozen.read_bytes() == before
    assert page.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(page)) as db:
        assert db.execute("SELECT event_key,mp3 FROM calls ORDER BY id").fetchall() == calls
        assert db.execute("SELECT recordings,waiting FROM shared_publication").fetchall() == [
            (1 + extra, 0)
        ]
    app = create_app(
        Folder(tmp_path),
        Config(web=Web(conversation_database=page.name, conversation_audio="results")),
    )
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5555)) as client:
        [item] = _items(client, words="edited fixture", all=1)
        [part] = item["parts"]
        assert part["utc"].startswith("2025-01-01T09:00:00.")
        assert part["transcript"] == "edited fixture"

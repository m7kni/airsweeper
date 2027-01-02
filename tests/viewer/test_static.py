"""The page as the server sends it, and its shared scripts in Node."""

from __future__ import annotations

import json
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path

from starlette.responses import Response
from starlette.testclient import TestClient

from airsweeper.viewer import create_app
from airsweeper.viewer.query import Filter, parse
from airsweeper.viewer.query.parse import _LISTS
from airsweeper.web.app import Guard
from tests.viewer.test_app import settings


class Page(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.files: list[str] = []
        self.inline: list[str] = []
        self.script = False
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = dict(attrs)
        self.script = tag == "script"
        if tag == "style" or any(name == "style" or name.startswith("on") for name in names):
            self.inline.append(tag)
        source = names.get("src") or (names.get("href") if tag == "link" else None)
        if source and not source.startswith("data:"):
            self.files.append(source)

    def handle_endtag(self, tag: str) -> None:
        self.script = False

    def handle_data(self, data: str) -> None:
        if self.script and data.strip():
            self.inline.append(data)


def test_single_cache_policy(tmp_path: Path) -> None:
    explicit = Response(headers={"Cache-Control": "private, no-store"})
    probe = TestClient(Guard(explicit, ()), "http://localhost")
    try:
        assert probe.get("/").headers.get_list("cache-control") == ["private, no-store"]
    finally:
        probe.close()

    (tmp_path / "map.pmtiles").write_bytes(b"PMTiles\x03" + bytes(32))
    with TestClient(
        create_app(settings(tmp_path, "map_file = 'map.pmtiles'")), "http://localhost"
    ) as client:
        assert client.get("/healthz").headers.get_list("cache-control") == ["no-store"]
        for url in ("/app.js", "/api/v1/map.pmtiles"):
            reply = client.get(url)
            assert reply.status_code == 200 and reply.headers["etag"]
            assert reply.headers.get_list("cache-control") == ["private, no-cache"]
        etag = client.get("/app.js").headers["etag"]
        checked = client.get("/app.js", headers={"if-none-match": etag})
        assert checked.status_code == 304 and not checked.content
        assert checked.headers.get_list("cache-control") == ["private, no-cache"]


def test_the_page_works_under_its_own_policy(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        reply = client.get("/")
        assert reply.status_code == 200
        policy = reply.headers["content-security-policy"]
        assert "default-src 'self'" in policy
        assert "unsafe" not in policy
        directives = [part.strip() for part in policy.split(";")]
        assert [part for part in directives if "blob:" in part] == ["media-src 'self' blob:"]
        page = Page(reply.text)
        assert page.inline == []
        kinds = {name: client.get(f"/{name}").headers["content-type"] for name in page.files}
        assert {name: kind.split(";")[0] for name, kind in kinds.items()} == {
            "core/style.css": "text/css",
            "core/early.js": "text/javascript",
            "app.js": "text/javascript",
        }
        assert client.get("/screens/none.js").json()["error"]["code"] == "not_found"
        assert client.get("/healthz").json() == {"status": "ok"}


def test_busy_content_keeps_full_contrast(tmp_path: Path) -> None:
    """A blanket fade also dims text. Shell checks the rendered colours with axe."""
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        reply = client.get("/core/style.css")
        assert reply.status_code == 200
    for rule in re.findall(r"\[aria-busy[^{}]*\{([^{}]*)\}", reply.text):
        for opacity in re.findall(r"\bopacity\s*:\s*([.\d]+)", rule):
            assert float(opacity) == 1, "busy content loses contrast"


def test_shared_scripts() -> None:
    _scripts()


def test_list_filters_match_backend() -> None:
    source = (
        Path(__file__).resolve().parents[2] / "src/airsweeper/viewer/static/core/search-complete.js"
    ).read_text()
    match = re.search(r"const LISTS = new Set\(\[(.*?)\]\);", source, re.DOTALL)
    assert match, "search-complete.js has no LISTS set"
    frontend = set(re.findall(r'"([^"]+)"', match.group(1)))
    assert frontend == set(_LISTS)


def test_decoder_field_completion_parses_and_filters() -> None:
    module = (
        Path(__file__).resolve().parents[2] / "src/airsweeper/viewer/static/core/search-complete.js"
    ).as_uri()
    script = f"""import {{ keys }} from {json.dumps(module)};
const schema = {{ names: [], types: {{ p25: ["opcode"] }}, exact: ["opcode"], enums: {{}} }};
console.log(JSON.stringify(keys("opcode", new Set(["p25"]), schema)));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    options = [one["value"] for one in json.loads(result.stdout)]
    assert options == [
        "opcode=",
        "field.opcode>=",
        "field.opcode<=",
        "field.opcode>",
        "field.opcode<",
    ]
    for option in options:
        query = option + "20"
        given, read = parse(query)
        assert Filter.read(given.json()) == given
        assert read and read[0]["text"] == query
        predicate = given.json()["fields"][0]
        assert predicate["name"] == "opcode"
        sign = option.removeprefix("field.").removeprefix("opcode")
        if sign == "=":
            assert predicate == {"name": "opcode", "value": "20"}
        else:
            assert predicate["value"] == 20 and predicate["op"] == sign


def test_transcript_state_autocomplete() -> None:
    _scripts(
        "--test-name-pattern=search autocomplete splits transcript_state comma lists and keeps quoted values whole"
    )


def test_readable_identity_names() -> None:
    _scripts("--test-name-pattern=item identities give readable kinds and roles")


def test_legacy_call_details() -> None:
    _scripts("--test-name-pattern=legacy call details retain fields without inventing observations")


def test_workbench_sample_link() -> None:
    _scripts("--test-name-pattern=the workbench requests the linked sample interval")


def test_live_sample_loss() -> None:
    _scripts("--test-name-pattern=live processing distinguishes an unknown sample loss count")


def _scripts(*options: str) -> None:
    result = subprocess.run(
        ["node", "--test", *options, Path(__file__).with_name("core.test.mjs")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

"""Compare the old page's band answers with the viewer on an invented plan."""

from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect
from psycopg import Connection
from starlette.testclient import TestClient

from airsweeper.catalogue import Catalogue
from airsweeper.config import Config
from airsweeper.storage import Folder
from airsweeper.web.app import create_app
from tests.viewer.data.sweep import SNAPSHOT
from tools.viewer.check_player import until
from tools.viewer.check_sweep import begin
from tools.viewer.run import Viewer

PLAN = """
[[band]]
low_hz = 147000000
high_hz = 150000001
name = "Example lower"
types = ["cw", "ft8"]
raster_hz = 12500
source = "Example handbook"

[[band]]
low_hz = 150000001
high_hz = 152000000
name = "Example upper"

[[band]]
low_hz = 156000000
high_hz = 161000000
name = "Example distant"
"""


def viewer_settings(folder: Path, pg: Connection) -> str:
    (folder / "example.toml").write_text(PLAN)
    return "reference_plan = 'example.toml'\n"


def parity(page: Page, viewer: Viewer) -> None:
    with TemporaryDirectory() as root:
        folder = Folder(Path(root))
        Catalogue(folder.catalogue).close()
        (folder.root / "example.toml").write_text(PLAN)
        app = create_app(folder, Config(bandplan="example.toml"))
        with TestClient(app, base_url="http://localhost") as old:
            for low, high, names in (
                (148000000, 150000001, ["Example lower"]),
                (150000001, 150000002, ["Example upper"]),
                (150000000, 150000002, ["Example lower", "Example upper"]),
                (152000000, 156000000, []),
                (148000000, 160000000, ["Example lower", "Example upper", "Example distant"]),
            ):
                path = f"bands?low={low}&high={high}"
                original = old.get("/api/" + path)
                current = page.request.get(viewer.url + "api/v1/" + path)
                assert original.status_code == current.status == 200
                assert current.json() == original.json()
                assert [b["name"] for b in current.json()["bands"]] == names


def exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    begin(page, viewer)
    parity(page, viewer)
    root = viewer.url + f"api/v1/sweep/{SNAPSHOT}/"

    def saved() -> list:
        replies = [page.request.get(root + name) for name in ("plan", "signals")]
        assert all(reply.ok for reply in replies)
        return [reply.json() for reply in replies]

    before = saved()
    writes = []
    page.on("request", lambda r: writes.append(r.method) if r.method != "GET" else None)
    summary = page.locator(".sweep-spectrum summary")
    if keyboard_only:
        viewer.tab_to(page, summary)
        page.keyboard.press("Enter")
    else:
        summary.click()
    table = page.get_by_role("table", name="Reference bands")
    row = table.get_by_role("row").filter(has_text="Example lower")
    expect(row).to_contain_text("147 to 150.000001")
    expect(row).to_contain_text("12.5 kHz")
    expect(row).to_contain_text("Example handbook")
    expect(row).to_contain_text("FT8")
    expect(table).to_contain_text("Example distant")
    if keyboard_only:
        page.keyboard.press("Enter")
        expect(table).not_to_be_visible()
        page.keyboard.press("Enter")
        expect(row).to_be_visible()
    else:
        zoom = page.get_by_label("Zoom to band")
        zoom.select_option("1")
        until(
            page,
            "() => document.querySelector('.sweep-spectrum details')?.innerText.includes('no entries')",
        )
        expect(table).not_to_be_visible()
        zoom.select_option("0")
        expect(table).to_contain_text("Example upper")
        expect(table).not_to_contain_text("Example distant")
    assert saved() == before
    assert not writes


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=True)

"""Compare the catalogue's spectrum inputs with the viewer's visible slice rows."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect
from starlette.testclient import TestClient

from airsweeper.catalogue import Catalogue
from airsweeper.config import Config
from airsweeper.storage import Folder
from airsweeper.viewer.import_sweep import import_sweep
from airsweeper.web.app import create_app
from tests.helpers import record
from tests.test_catalogue import analysed
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer


def scene(folder: Folder) -> None:
    folder.make()
    meta, reader = record(folder.recordings, [], seconds=0.125)
    reader.close()
    with closing(Catalogue(folder.catalogue)) as catalogue:
        for index, (radio, centre, width, gain) in enumerate(
            [
                ("EX-A", 450, 1, None),
                ("EX-B", 433, 2, 0),
                ("EX-A", 433, 2, 8),
                ("EX-A", 433, 1, 12),
                ("EX-A", 433, 2, 16),
            ]
        ):
            one = replace(
                meta,
                name=f"slice-{index}",
                radio=radio,
                centre_hz=centre * 1000000,
                usable_hz=width * 1000000,
                gain=gain,
            )
            key = catalogue.add_recording(one, 0)
            if index:
                result = analysed()
                if index in (2, 4):
                    result = replace(
                        result,
                        floor_db=-90 + index,
                        clip=index / 1000,
                        turned_off=("flex" if index == 2 else "pocsag",),
                        not_examined=index,
                    )
                catalogue.store(key, result)


def catalogue_rows(folder: Folder) -> list[dict]:
    with TestClient(
        create_app(folder, Config()), "http://localhost", client=("127.0.0.1", 50000)
    ) as old:
        return old.get("/api/slices").raise_for_status().json()["slices"]


def paging(page: Page, viewer: Viewer) -> None:
    with TemporaryDirectory() as root:
        folder = Folder(Path(root))
        folder.make()
        meta, reader = record(folder.recordings, [], seconds=0.125)
        reader.close()
        with closing(Catalogue(folder.catalogue)) as catalogue:
            for i in range(52):
                one = replace(meta, name=f"page-{i}", radio="EX-A", centre_hz=(200 + i) * 1000000)
                catalogue.store(catalogue.add_recording(one, 0), analysed())
        original = catalogue_rows(folder)
        snapshot = import_sweep(viewer.pg, folder)
    url = f"{viewer.url}api/v1/sweep/{snapshot}/slices?receiver=EX-A"
    first = page.request.get(url).json()
    assert first["next"] == 50
    last = page.request.get(url + "&offset=50").json()
    empty = page.request.get(url + "&offset=100").json()
    assert first["slices"] + last["slices"] == original
    assert last["next"] is None and empty["slices"] == []
    for result in (first, last, empty):
        assert (result["total"], result["visits"]) == (52, 52)
    visit(page, viewer, f"#/sweep?tab=slices&snapshot={snapshot}&receiver=EX-A")
    page.get_by_role("button", name="Next 50").click()
    rows = page.get_by_role("table", name="Survey slices").locator("tbody tr")
    expect(rows).to_have_count(2)
    expect(rows.last).to_contain_text("251.000 MHz")
    page.get_by_role("button", name="Previous 50").click()
    expect(rows).to_have_count(50)


def begin(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    with TemporaryDirectory() as root:
        folder = Folder(Path(root))
        scene(folder)
        original = catalogue_rows(folder)
        snapshot = import_sweep(viewer.pg, folder)
    answer = page.request.get(f"{viewer.url}api/v1/sweep/{snapshot}/slices")
    assert answer.ok, answer.text()
    data = answer.json()
    assert (data["total"], data["visits"]) == (4, 5)
    # The catalogue takes the maximum JSON string rather than the union, and
    # reports an empty list even for a recording with no analysis.
    original.sort(key=lambda row: (row["centre_hz"], row["radio"], row["usable_hz"]))
    assert original[1]["turned_off"] == ["pocsag"] and original[3]["turned_off"] == []
    original[1]["turned_off"] = ["flex", "pocsag"]
    original[3]["turned_off"] = None
    assert data["slices"] == original, data
    visit(page, viewer, "#/sweep?radio=only%3AEX-B")


def check(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    page.get_by_role("link", name="Slices", exact=True).click()
    table = page.get_by_role("table", name="Survey slices")
    expect(table).to_be_visible()
    rows = table.locator("tbody tr")
    assert rows.nth(1).get_by_role("cell").all_inner_texts() == [
        "433.000 MHz",
        "EX-A",
        "2.000 MHz",
        "2",
        "0.25",
        "-87.0 dB",
        "12.0 dB",
        "0.4%",
        "6",
        "flex, pocsag",
    ]
    assert rows.nth(2).get_by_role("cell").all_inner_texts()[-4:] == ["0.0 dB", "0%", "0", "None"]
    assert rows.nth(3).get_by_role("cell").all_inner_texts()[-5:] == ["Unknown"] * 5
    page.get_by_label("Slice receiver").select_option("EX-A")
    expect(page.get_by_role("heading", name="3 slices · 4 visits")).to_be_visible()
    expect(table).not_to_contain_text("EX-B")
    page.get_by_role("link", name="Signals", exact=True).click()
    expect(page.get_by_label("Heard by")).to_have_value("only:EX-B")
    page.get_by_role("link", name="Slices", exact=True).click()
    expect(page.get_by_label("Slice receiver")).to_have_value("EX-A")
    expect(table).to_contain_text("450.000 MHz")
    paging(page, viewer)


def keyboard(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    viewer.tab_to(page, page.get_by_role("link", name="Slices", exact=True))
    page.keyboard.press("Enter")
    until(page, "() => document.querySelector('select[name=receiver]') !== null")
    picker = page.get_by_label("Slice receiver")
    viewer.tab_to(page, picker)
    page.keyboard.press("End")
    table = page.get_by_role("table", name="Survey slices")
    expect(table.locator("tbody tr")).to_have_count(1)
    expect(table).to_contain_text("EX-B")
    page.go_back()
    expect(table.locator("tbody tr")).to_have_count(4)
    expect(picker).to_have_value("")
    expect(page.get_by_role("heading", name="4 slices · 5 visits")).to_be_visible()

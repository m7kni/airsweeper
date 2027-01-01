"""Keep an invented search scope through URLs, alert preview and alert readback."""

import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, Response, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tools.viewer.check_edits import activate
from tools.viewer.check_reflow_access import HIT
from tools.viewer.check_search import catch_up, prepare, settled, shown, visit
from tools.viewer.run import Viewer

EDITS = True
BBOX = "-0.005,-0.025,0.02,0.025"
NEAR = "0,0,2"
GROUPS = "(id:EX-A OR id:EX-B) (id:EX-A OR id:EX-C)"
TYPED = f"bbox:{BBOX} near:{NEAR} -id:EX-Veto {GROUPS}"


def fixture(viewer: Viewer) -> tuple[str, dict[int, str]]:
    rec = data.Recording("scope-test", "EX-Scope", datetime(2025, 1, 1, tzinfo=UTC), data.TRUNKED)
    for second, x, y, parties in (
        (1, 2, 2, ("EX-A",)),
        (2, 3, 3, ("EX-B", "EX-C")),
        (3, -10, 0, ("EX-A",)),  # Near, but outside the box
        (4, 19, 20, ("EX-A",)),  # Inside the box, but too far from the centre
        (5, 4, 4, ("EX-A", "EX-Veto")),
        (6, 5, 5, ("EX-B",)),  # Only one of the two groups matches
    ):
        rec.add(
            "positions", "dmr-lrrp", second, passed=True, check="example",
            longitude=x / 1000, latitude=y / 1000,
            decoded={"parties": [{"role": "sender", "scheme": "dmr-radio", "value": who} for who in parties]},
        )  # fmt: skip
    with TemporaryDirectory() as folder:
        path = Path(folder) / "scope.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, rec.rows, rec.source)
        listen_search.sync(viewer.pg, path)
    catch_up(viewer)
    rows = viewer.pg.execute(
        """SELECT extract(second FROM e.t), e.event_key FROM radio.event e
        JOIN radio.recording r ON r.id=e.recording_id WHERE r.radio=%s""",
        (rec.receiver,),
    ).fetchall()
    return str(rec.source["uid"][:32]), {int(second): key for second, key in rows}


def replied(response: Response, endpoint: str) -> bool:
    return urlsplit(response.url).path == f"/api/v1/{endpoint}"


def filters_at(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).fragment.partition("?")[2])


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    recording, items = fixture(viewer)
    press = activate(page, viewer, keys)
    expected_items = [(items[i], recording) for i in (2, 1)]

    def identity(value: str) -> dict:
        return {"identities": [{"value": value}]}

    expected = {
        "bbox": [-0.005, -0.025, 0.02, 0.025],
        "near": [0, 0, 2],
        "exclude_identities": [{"value": "EX-Veto"}],
        "recordings": [recording],
        "all_of": [
            {"any_of": [identity("EX-A"), identity("EX-B")]},
            {"any_of": [identity("EX-A"), identity("EX-C")]},
        ],
    }

    def read_search(response: Response, wanted: dict = expected) -> None:
        assert response.ok, response.text()
        answer = response.json()
        assert answer["filter"] == wanted
        assert [(row["key"], row["recording"]) for row in answer["items"]] == expected_items
        settled(page)
        assert shown(page) == [key for key, _ in expected_items]

    def type_in(box: Locator, text: str) -> None:
        if keys:
            if not box.evaluate("node => node === document.activeElement"):
                viewer.tab_to(page, box)
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.insert_text(text)
        else:
            box.fill(text)

    start = "2025-01-01T00:00:01.000000Z"
    types = ["dmr-lrrp", "pocsag"]
    mixed = expected | {"types": types, "from": start}
    initial = {"q": [TYPED], "recording": [recording], "type": types, "from": [start]}
    with page.expect_response(lambda r: replied(r, "search")) as result:
        visit(page, viewer, "#/search?" + urlencode(initial, doseq=True))
    read_search(result.value, mixed)
    press(page.get_by_role("link", name="Create alert", exact=True))
    assert filters_at(page.url) == initial | {"tab": ["new"]}
    name = "Invented position scope"
    type_in(page.get_by_role("textbox", name="Alert name"), name)
    preview = page.get_by_role("button", name="Preview", exact=True)
    press(preview)
    expect(page.get_by_role("heading", name="Past matches · 2 transmissions")).to_be_visible()
    press(page.get_by_role("button", name="Save alert", exact=True))
    card = page.get_by_role("heading", name=name, exact=True).locator("xpath=ancestor::section")
    expect(card).to_be_visible()
    alerts = page.request.get(f"{viewer.url}api/v1/alerts")
    assert alerts.ok
    [saved] = [row for row in alerts.json()["alerts"] if row["name"] == name]
    assert saved["filter"] == mixed
    press(card.get_by_text("Rule details", exact=True))
    reopen = card.get_by_role("link", name="Open in Search", exact=True)
    assert reopen.is_visible(), "Saved grouped alert has no Open in Search link"
    with page.expect_response(lambda r: replied(r, "search")) as result:
        press(reopen)
    read_search(result.value, mixed)

    # The ordinary Type control must reflect the saved choices, not compete with a hidden copy.
    pager = page.get_by_role("group", name="Type", exact=True).get_by_role(
        "checkbox", name="POCSAG pager", exact=True
    )
    expect(pager, "Reopened scope did not select its saved POCSAG type").to_be_checked()
    narrowed = mixed | {"types": ["dmr-lrrp"]}
    with page.expect_response(lambda r: replied(r, "search")) as result:
        press(pager)
    read_search(result.value, narrowed)
    params = filters_at(page.url)
    assert params.pop("type") == narrowed["types"]
    assert params.pop("from") == [start]
    assert params.pop("recording") == [recording]
    assert set(params) == {"filter"}
    assert json.loads(params["filter"][0]) == {
        k: v for k, v in expected.items() if k != "recordings"
    }

    # Round-trip the refined scope into another alert without rewriting its boolean groups.
    press(page.get_by_role("link", name="Create alert", exact=True))
    type_in(page.get_by_role("textbox", name="Alert name"), "Copied position scope")
    with page.expect_response(lambda r: replied(r, "alerts/preview")) as result:
        press(preview)
    assert result.value.ok, result.value.text()
    assert result.value.request.post_data_json["search"]["filter"] == narrowed
    assert result.value.json()["count"] == 2

    # Explicit parameters use the same interpretation as the typed predicates.
    explicit = {
        "bbox": BBOX,
        "near": NEAR,
        "exclude_id": "EX-Veto",
        "q": GROUPS,
        "recording": recording,
    }
    with page.expect_response(lambda r: replied(r, "search")) as result:
        visit(page, viewer, "#/search?" + urlencode(explicit))
    read_search(result.value)
    assert filters_at(page.url) == {k: [v] for k, v in explicit.items()}

    for bad in (
        {"filter": "[]"},
        {"filter": "not an object"},
        {"bbox": "0,,1,1"},
        {"filter": json.dumps({"types": ["dmr-lrrp"]}), "type": "pocsag"},
    ):
        visit(page, viewer, "#/search?" + urlencode(bad))
        expect(page.get_by_role("heading", name="Nothing was searched")).to_be_visible()
        assert shown(page) == []

    for width in (320, 639):
        page.set_viewport_size({"width": width, "height": 760})
        visit(page, viewer, "#/home")
        header = page.get_by_role("banner")
        top = header.get_by_role("combobox", name="Search everything", exact=True)
        assert top.is_visible(), "Header search is hidden below 640 CSS pixels"
        for control in (
            top,
            header.get_by_role("combobox", name="Times in"),
            header.get_by_role("button", name="Menu", exact=True),
            header.get_by_role("button", name="Keyboard shortcuts", exact=True),
            header.get_by_role(
                "button",
                name="Use the light theme" if viewer.theme == "dark" else "Use the dark theme",
            ),
        ):
            box = control.bounding_box()
            assert box and min(box["width"], box["height"]) >= 24 and control.evaluate(HIT)
            assert 0 <= box["x"] <= box["x"] + box["width"] <= width
        if not keys:
            top.click()
        type_in(top, "kind:mess")
        expect(header.get_by_role("option", name="kind:message", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        expect(top).to_have_attribute("aria-expanded", "false")
        expect(top).to_be_focused()
        typed = f"{TYPED} recording:{recording}"
        type_in(top, typed)
        with page.expect_response(lambda r: replied(r, "search")) as result:
            page.keyboard.press("Enter")
        read_search(result.value)
        assert filters_at(page.url) == {"q": [typed]}


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)

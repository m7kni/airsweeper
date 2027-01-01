"""Browse a bounded page, then find the same signal in two invented catalogues."""

from uuid import uuid4

from playwright.sync_api import Page, expect
from psycopg.types.json import Jsonb

from tools.viewer.check_catalogue import saved, viewer_settings
from tools.viewer.check_edits import activate
from tools.viewer.check_search import visit
from tools.viewer.run import Viewer

EDITS = True
__all__ = ["viewer_settings"]


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    with viewer.pg.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO viewer.catalogue_entry(id,source,slug,detail) VALUES(%s,%s,%s,%s)",
            [
                (
                    uuid4(),
                    "Invented shelf",
                    f"pilot-{i:03}",
                    Jsonb(
                        {
                            "name": f"Pilot {i:03}",
                            "count": 0,
                            "examples": [],
                            "category": "lab",
                            "bands": ["Bench band"],
                            "artemis": {"frequency": [123456], "bandwidth": [12000], "acf": [2.5]},
                        }
                    ),
                )
                for i in range(70)
            ]
            + [
                (
                    uuid4(),
                    "Another shelf",
                    "pilot-000",
                    Jsonb(
                        {
                            "name": "Pilot 000",
                            "count": 0,
                            "examples": [],
                            "category": "lab",
                            "bands": ["Bench band"],
                        }
                    ),
                )
            ],
        )
    visit(page, viewer, "#/catalogue?q=Pilot")
    press = activate(page, viewer, keys)
    first = page.get_by_role("link", name="Pilot 000", exact=True)
    first.first.wait_for()
    assert first.count() == 1, "Identical catalogue entries rendered more than once"
    expect(page.get_by_role("link", name="Another shelf", exact=True)).to_be_visible()
    last = page.get_by_role("link", name="Pilot 069", exact=True)
    expect(last).to_have_count(0)
    press(page.get_by_role("button", name="Next page"))
    expect(last).to_be_visible()
    expect(first).to_have_count(0)
    page.reload()
    expect(last).to_be_visible()
    visit(
        page, viewer, "#/catalogue?q=Pilot+000&frequency=123500&bandwidth=12100&acf=2.55&group=band"
    )
    expect(first).to_be_visible()
    expect(page.get_by_role("heading", name="Bench band", exact=True)).to_be_visible()
    visit(page, viewer, "#/catalogue?q=Pilot+000&frequency=123500&frequency_tol=0")
    expect(first).to_have_count(0)
    expect(page.get_by_text("No matching entries. Try removing a filter.")).to_be_visible()
    visit(page, viewer, "#/catalogue?q=Pilot&direction=desc")
    expect(last).to_be_visible()
    expect(first).to_have_count(0)
    saved(viewer)
    visit(page, viewer, "#/catalogue?q=Garden+radio")
    image = page.get_by_role("img", name="Garden radio preview")
    expect(image).to_have_attribute("loading", "lazy")
    expect(image).to_have_js_property("complete", True)
    assert image.evaluate("node => node.naturalWidth") > 0


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)

"""Sweep summaries, saved-snapshot changes and filtered downloads in the viewer."""

import csv
import io
import json
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data.sweep import PAGER, SNAPSHOT, fill
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

OTHER = "00000000-0000-4000-8000-000000000003"


def setup(viewer: Viewer) -> None:
    prepare(viewer)
    fill(viewer.pg)
    with viewer.pg.transaction():
        viewer.pg.execute("SET LOCAL search_path=viewer_derived,public")
        viewer.pg.execute(
            """UPDATE sweep_signal SET type='POCSAG pager', band=' =1+1'
            WHERE sweep=%s AND key=%s""",
            (SNAPSHOT, PAGER),
        )
        viewer.pg.execute(
            """INSERT INTO sweep(id,imported,low_hz,cell_hz,radios,main_visits,main)
            VALUES (%s,now()+interval '1 second',148000000,4000000,ARRAY['EX-A'],4,2)""",
            (OTHER,),
        )
        viewer.pg.execute(
            """INSERT INTO sweep_signal(sweep,position,key,scan,hz,type,heard,covered,duty,levels)
            VALUES (%s,1,gen_random_uuid(),'main',150000000,'POCSAG pager',1,4,0.25,'{"EX-A":24}'),
                   (%s,2,gen_random_uuid(),'main',150300000,'EX new',1,2,0.5,'{"EX-A":7}')""",
            (OTHER, OTHER),
        )
        viewer.pg.execute(
            """INSERT INTO sweep_plan(sweep,position,centre_hz,radio) VALUES
            (%s,1,150000000,'EX-A'),(%s,2,150300000,'EX-A'),
            (%s,3,150300000,'EX-A'),(%s,4,150300000,'EX-A')""",
            (OTHER, OTHER, OTHER, OTHER),
        )
        viewer.pg.execute(
            """INSERT INTO sweep_outcome VALUES
            (%s,1,'invented','slice','ran',2,NULL),(%s,2,'invented','slice','ran',0,NULL),
            (%s,3,'invented','slice','failed',3,'timeout'),
            (%s,4,'invented','slice','not examined',0,NULL),
            (%s,1,'other','slice','disabled',0,NULL)""",
            (OTHER, OTHER, OTHER, OTHER, OTHER),
        )


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    def activate(target: Locator) -> None:
        expect(target).to_be_visible()
        if keys:
            if not target.evaluate("node => node === document.activeElement"):
                viewer.tab_to(page, target)
            page.keyboard.press("Enter")
        else:
            target.click()

    setup(viewer)
    visit(page, viewer, f"#/sweep?snapshot={SNAPSHOT}&type=POCSAG+pager")
    history = page.get_by_role("button", name="History of POCSAG pager at 150.000 MHz")
    activate(history)
    box = page.get_by_role("dialog", name="Signal history")
    with page.expect_request(lambda r: urlsplit(r.url).path == "/api/v1/register") as sent:
        activate(box.get_by_role("button", name="Check Ofcom register"))
    assert parse_qs(urlsplit(sent.value.url).query).get("type") == ["pocsag"], (
        "Known signal type was not sent to the register"
    )
    if keys:
        page.keyboard.press("Escape")
    else:
        activate(box.get_by_role("button", name="Close", exact=True))

    axis = page.get_by_role("group", name="Band heatmap")
    expect(axis.get_by_text("152.000 MHz", exact=True)).to_be_visible()
    expect(axis.get_by_text("0 signals", exact=True)).to_be_visible()
    with page.expect_download() as download:
        activate(page.get_by_role("button", name="Export CSV"))
    rows = list(csv.DictReader(io.StringIO(download.value.path().read_text())))
    assert [(r["type"], r["hz"], r["band"]) for r in rows] == [
        ("POCSAG pager", "150000000", "' =1+1")
    ]
    with page.expect_download() as download:
        activate(page.get_by_role("button", name="Export JSON"))
    data = json.loads(download.value.path().read_text())
    assert [(r["type"], r["hz"], r["band"]) for r in data] == [("POCSAG pager", 150000000, " =1+1")]

    activate(page.get_by_role("link", name="Plan", exact=True))
    plan = page.get_by_role("table", name="Sweep plan")
    order = plan.get_by_role("link", name="Centre")
    activate(order)
    expect(plan.get_by_role("columnheader", name="Centre")).to_have_attribute(
        "aria-sort", "ascending"
    )
    expect(order).to_be_focused()
    activate(order)
    expect(page.get_by_role("table", name="Sweep plan").get_by_role("row").nth(1)).to_contain_text(
        "154.000 MHz"
    )

    switch = page.get_by_role("combobox", name="Saved sweep")
    if keys:
        viewer.tab_to(page, switch)
        page.keyboard.press("Home")
    else:
        switch.select_option(OTHER)
    expect(switch).to_have_value(OTHER)
    expect(page.get_by_text("Unknown sensitive", exact=False)).to_have_count(0)
    activate(page.get_by_role("link", name="Snapshot changes"))
    diff = page.get_by_role("table", name="Snapshot changes")
    expect(diff.get_by_role("row").filter(has_text="POCSAG pager")).to_contain_text("5.0 dB")
    expect(diff.get_by_role("row").filter(has_text="POCSAG pager")).to_contain_text("-10.42 pp")
    expect(diff.get_by_role("row").filter(has_text="EX new")).to_contain_text("New")
    expect(diff.get_by_role("row").filter(has_text="EX mesh")).to_contain_text("Vanished")
    expect(diff).not_to_contain_text("EX pager repeat")

    activate(page.get_by_role("link", name="Detector outcomes"))
    aggregate = page.get_by_role("table", name="Detector summary")
    invented = aggregate.get_by_role("row").filter(has_text="invented")
    expect(invented).to_be_visible()
    counts = [cell.inner_text() for cell in invented.get_by_role("cell").all()]
    assert counts[:9] == ["invented", "slice", "2", "1", "50%", "1", "0", "1", "5"]
    fault = page.get_by_role("combobox", name="Fault class")
    if keys:
        viewer.tab_to(page, fault)
        page.keyboard.press("t")
    else:
        fault.select_option("timeout")
    activate(page.get_by_role("button", name="Apply outcome filters"))
    expect(aggregate).not_to_contain_text("other")
    activate(aggregate.get_by_role("link", name="Slices for invented"))
    affected = page.get_by_role("table", name="Affected slices")
    expect(affected.get_by_role("row")).to_have_count(2)
    activate(affected.get_by_role("link", name="Slice 3"))
    expect(page.get_by_role("heading", name="Slice 3 of 4", exact=False)).to_be_visible()
    expect(page.get_by_role("table", name="Detector outcomes")).to_contain_text("timeout")


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)

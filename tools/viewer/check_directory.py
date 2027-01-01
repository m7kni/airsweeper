"""Browse and edit invented identities, then find their channels and recorded examples."""

import re
from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import Locator, Page, expect
from psycopg import Connection

from tests.viewer import data
from tools.viewer.check_calls import load
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer

EDITS = True
BASE = 150_000_000
MIXED = 152_000_000


def viewer_settings(folder: Path, pg: Connection) -> str:
    (folder / "directory-plan.toml").write_text("""[[band]]
low_hz = 150000001
high_hz = 150010000
name = "Example directory band"
""")
    return "reference_plan = 'directory-plan.toml'\n"


def fixture(viewer: Viewer) -> None:
    made = data.Recording(
        "directory-browser", "EX-Receiver", datetime(2025, 1, 1, tzinfo=UTC), BASE
    )
    for i, (value, freq, seconds) in enumerate(
        (("EX-Dir-One", BASE + 2000, 2), ("EX-Dir-Two", BASE + 3000, 3))
    ):
        made.add(
            "calls",
            "dmr",
            i + 1,
            source=value,
            talkgroup="EX-Dir-Group",
            frequency_hz=freq,
            seconds=seconds,
            status="ok",
        )
    load(viewer, made)
    mixed = data.Recording("directory-mixed", "EX-Receiver", datetime(2025, 1, 1, tzinfo=UTC), BASE)
    for i in range(2):
        mixed.add(
            "calls",
            "dmr",
            10 + i,
            source=f"EX-Mix-DMR-{i}",
            talkgroup="EX-Mix-Group",
            frequency_hz=MIXED + 5000,
            seconds=1,
            status="ok",
        )
    for i in range(4):
        mixed.add(
            "calls",
            "nxdn",
            20 + i,
            source=f"EX-Mix-NXDN-{i}",
            talkgroup="EX-Mix-Group",
            frequency_hz=MIXED + 6000,
            seconds=1,
            status="ok",
        )
    mixed.add(
        "calls",
        "dmr",
        30,
        source="EX-Single",
        talkgroup="EX-Mix-Group",
        frequency_hz=MIXED + 8000,
        seconds=1,
        status="ok",
    )
    load(viewer, mixed)
    prepare(viewer)


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    fixture(viewer)
    press = activate(page, viewer, keys, most=300)

    def enter(target: Locator, text: str) -> None:
        if keys:
            viewer.tab_to(page, target, most=300)
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.type(text)
        else:
            target.fill(text)

    def select(label: str, position: int) -> None:
        field = page.get_by_role("combobox", name=label)
        if keys:
            viewer.tab_to(page, field, most=300)
            page.keyboard.press("Home")
            for _ in range(position):
                page.keyboard.press("ArrowDown")
        else:
            field.select_option(index=position)

    visit(page, viewer, "#/identity?start=2025-01-01&end=2025-01-02")
    nav = page.get_by_role("navigation", name="Identity directory")
    expect(nav.get_by_role("link", name="All identities")).to_have_attribute("aria-current", "page")
    table = page.get_by_role("table", name="Observed identities")
    expect(table.get_by_role("row").filter(has_text="EX-Dir-One")).to_be_visible()
    enter(page.get_by_label("Scheme", exact=True), "dmr-radio")
    enter(page.get_by_label("Role", exact=True), "sender")
    enter(page.get_by_label("Search identities"), "EX-Dir")
    select("Name status", 2)
    select("Sort by", 2)
    press(page.get_by_role("button", name="Apply", exact=True))
    rows = table.locator("tbody tr")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("EX-Dir-Two")
    expect(page.get_by_label("From (UTC)")).to_have_value("2025-01-01")
    press(table.get_by_role("button", name="Name EX-Dir-One (dmr-radio)", exact=True))
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    page.keyboard.type("Example desk")
    press(dialog.get_by_role("button", name="Save", exact=True))
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("EX-Dir-Two")

    press(nav.get_by_role("link", name="Named", exact=True))
    person = page.get_by_role("table", name="Names").get_by_role(
        "link", name="Example desk (EX-Dir-One)"
    )
    press(person)
    press(page.get_by_role("button", name="Group identities", exact=True))
    expect(dialog).to_be_visible()
    page.keyboard.type("Example station")
    press(dialog.get_by_role("button", name="Save", exact=True))
    expect(page.get_by_text("Entity: Example station", exact=True)).to_be_visible()
    press(
        page.get_by_role("navigation", name="Main").get_by_role(
            "link", name="Identities", exact=True
        )
    )
    press(nav.get_by_role("link", name="Entities", exact=True))
    group = (
        page.get_by_role("table", name="Entities")
        .get_by_role("row")
        .filter(has_text="Example station")
    )
    expect(group).to_contain_text("Example desk")
    press(group.get_by_role("button", name="Change group for EX-Dir-One (dmr-radio)", exact=True))
    expect(dialog.get_by_label("Entity name")).to_have_value("Example station")
    page.keyboard.press("Escape")
    press(nav.get_by_role("link", name="Who talks to whom", exact=True))
    matrix = page.get_by_role("table", name="Directed pairs")
    expect(matrix.get_by_role("row").filter(has_text="Example desk")).to_contain_text(
        "EX-Dir-Group"
    )

    press(
        page.get_by_role("navigation", name="Main").get_by_role("link", name="Channels", exact=True)
    )
    directory = page.get_by_role("table", name="Frequency directory")
    select("Band", 1)
    enter(page.get_by_label("From (Hz)"), str(BASE + 1500))
    enter(page.get_by_label("Below (Hz)"), str(BASE + 4000))
    select("Group frequencies", 1)
    select("Sort by", 2)
    press(page.get_by_role("button", name="Apply", exact=True))
    row = directory.locator("tbody tr")
    expect(row).to_have_count(1)
    expect(row).to_contain_text("Example directory band")
    expect(row).to_contain_text("dmr: 2")
    expect(row).to_contain_text("Not available")  # a copy loaded without exact-frequency totals
    expect(row.get_by_role("link", name="Workbench")).to_have_attribute(
        "href", re.compile(r"#/workbench\?recording=.+&key=.+")
    )
    expect(row.get_by_role("link", name="Calls")).to_have_attribute(
        "href", re.compile(r"#/calls\?freq=")
    )
    expect(row.get_by_role("link", name="Sweep")).to_have_attribute(
        "href", re.compile(r"#/sweep\?hz=")
    )
    press(page.get_by_text("Spectrum activity by MHz", exact=True))
    activity = page.get_by_role("table", name="Spectrum activity")
    expect(activity).to_contain_text("150 to 151 MHz")
    expect(activity.get_by_role("row").filter(has_text="dmr")).to_contain_text("5 s")
    press(row.get_by_role("link", name="Register"))
    expect(page.get_by_role("heading", name="Register for 150.002 MHz")).to_be_visible()
    page.go_back()
    press(row.get_by_role("link", name="Search"))
    settled(page)
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()

    # A grouped bucket adopts its busiest observed pair, never the protocol at another frequency.
    visit(
        page,
        viewer,
        f"#/channels?low={MIXED + 4500}&high={MIXED + 6500}&raster=6250",
    )
    directory = page.get_by_role("table", name="Frequency directory")
    mixed_row = directory.locator("tbody tr")
    expect(mixed_row).to_have_count(1)
    expect(mixed_row).to_contain_text("nxdn: 4, dmr: 2")
    register = mixed_row.get_by_role("link", name="Register")
    expect(register).to_have_attribute(
        "href", f"#/channels?hz={MIXED + 6000}&type=nxdn&tab=register"
    )
    press(register)
    expect(page.get_by_role("heading", name="Register for 152.006 MHz")).to_be_visible()
    page.go_back()

    # A single observed pair keeps the direct register link and heading.
    visit(
        page,
        viewer,
        f"#/channels?low={MIXED + 7500}&high={MIXED + 8500}&raster=6250",
    )
    single_row = page.get_by_role("table", name="Frequency directory").locator("tbody tr")
    expect(single_row).to_have_count(1)
    single_register = single_row.get_by_role("link", name="Register")
    expect(single_register).to_have_attribute(
        "href", f"#/channels?hz={MIXED + 8000}&type=dmr&tab=register"
    )
    press(single_register)
    expect(page.get_by_role("heading", name="Register for 152.008 MHz")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)

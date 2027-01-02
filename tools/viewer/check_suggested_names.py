"""Saved channel names, inline name suggestions and adopting a register match in Calls."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

from playwright.sync_api import Page, expect

from airsweeper import reference
from tests.test_reference import HEAD
from tests.viewer.data import calls
from tools.viewer import check_calls, check_suggestions
from tools.viewer.check_edits import activate
from tools.viewer.check_search import settled, visit
from tools.viewer.run import Viewer

EDITS = True
CHANNEL_HZ = 451_000_000
CHANNEL_WHO = "channel:dmr:451000000"
GROUP_WHO = "dmr-group::EX-TG-Lamp"
RADIO_WHO = "dmr-radio::EX-301"


@contextmanager
def viewer_settings(folder: Path, _pg: object) -> Iterator[str]:
    source = folder / "invented-register.csv"
    source.write_text(
        f"{HEAD}\n"
        f"{CHANNEL_HZ},T,12500,25,W,E,10,11K0F3E,-,-,Example Council,Business Radio,,,,\n"
        f"{CHANNEL_HZ},T,12500,25,W,E,10,11K0F3E,-,-,Example Network Ltd,Business Radio,,,,\n"
    )
    target = folder / "invented-register.zst"
    assert reference.build(source, target, date(2026, 1, 2)) == 2
    previous = os.environ.get("VIEWER_INVENTED_REGISTER")
    os.environ["VIEWER_INVENTED_REGISTER"] = str(target)
    try:
        yield ""
    finally:
        if previous is None:
            os.environ.pop("VIEWER_INVENTED_REGISTER", None)
        else:
            os.environ["VIEWER_INVENTED_REGISTER"] = previous


def named(viewer: Viewer, identity: str) -> str | None:
    row = viewer.pg.execute(
        "SELECT name FROM viewer.name WHERE identity=%s", (identity,)
    ).fetchone()
    return row[0] if row else None


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    check_suggestions.start(viewer)
    call_keys = check_calls.keys(viewer)
    three = call_keys["ex-lamp-three.mp3"]
    press = activate(page, viewer, keys, most=500)

    visit(page, viewer, "#/calls?freq=451000000")
    settled(page)
    card = page.locator(f"#view .rows .conv[data-keys~='{three}']")
    expect(card).to_contain_text("Possibly EX Lantern")

    visit(page, viewer, f"#/calls?item={three}")
    settled(page)
    panel = page.get_by_role("complementary", name="Details")
    conversation = panel.locator(".conversation")
    expect(conversation).to_contain_text("Possibly EX Lantern")

    # Inline review of the group suggestion: Edit saves a name without leaving Calls.
    group_row = panel.locator(".suggestions-inline p").filter(has_text="Possibly EX Lamps")
    expect(group_row).to_be_visible()
    press(group_row.get_by_role("button", name="Edit", exact=True))
    dialog = page.get_by_role("dialog").filter(has_text="Name EX-TG-Lamp")
    name_box = dialog.get_by_role("textbox", name="Name")
    expect(name_box).to_have_value("EX Lamps")
    if keys:
        page.keyboard.insert_text("EX Lamps Edited")
    else:
        name_box.fill("EX Lamps Edited")
    press(dialog.get_by_role("button", name="Save", exact=True))
    expect(panel).to_contain_text("EX Lamps Edited")
    assert named(viewer, GROUP_WHO) == "EX Lamps Edited"

    # Refuse the withheld radio candidate, then Accept the next one, inline.
    withheld = panel.locator(".suggestions-inline p").filter(has_text="Possibly a withheld listing")
    expect(withheld).to_be_visible()
    press(withheld.get_by_role("button", name="Refuse", exact=True))
    radio_row = panel.locator(".suggestions-inline p").filter(has_text="Possibly EX Desk")
    expect(radio_row).to_be_visible()
    press(radio_row.get_by_role("button", name="Accept", exact=True))
    expect(panel).not_to_contain_text("Possibly EX Desk")
    assert named(viewer, RADIO_WHO) == "EX Desk"

    # Register lookup is one click from both the summary and the conversation header.
    summary_lookup = (
        panel.locator("section")
        .filter(has_not=page.locator(".conversation"))
        .get_by_role("button", name="Register lookup")
    )
    expect(panel.get_by_role("button", name="Register lookup")).to_have_count(2)
    expect(summary_lookup).to_have_count(1)

    def register_row(dialog, name):
        return dialog.get_by_role("listitem").filter(has_text=name)

    press(conversation.get_by_role("button", name="Register lookup"))
    register = page.get_by_role("dialog", name="Register lookup")
    expect(register).to_contain_text("Example Council")
    expect(register).to_contain_text("451.000 MHz")
    press(
        register_row(register, "Example Council").get_by_role(
            "button", name="Use as name...", exact=True
        )
    )
    naming = page.get_by_role("dialog").filter(has_text="Name 451000000 on Channel")
    expect(naming.get_by_role("textbox", name="Name")).to_have_value("Example Council")
    press(naming.get_by_role("button", name="Save", exact=True))
    expect(conversation.locator(".channel-name")).to_have_text("Example Council")
    assert named(viewer, CHANNEL_WHO) == "Example Council"

    # A saved channel name is replaced from the summary without a guarded-write conflict.
    press(summary_lookup)
    register = page.get_by_role("dialog", name="Register lookup")
    press(
        register_row(register, "Example Network Ltd").get_by_role(
            "button", name="Use as name...", exact=True
        )
    )
    naming = page.get_by_role("dialog").filter(has_text="Name 451000000 on Channel")
    expect(naming.get_by_role("textbox", name="Name")).to_have_value("Example Network Ltd")
    press(naming.get_by_role("button", name="Save", exact=True))
    expect(conversation.locator(".channel-name")).to_have_text("Example Network Ltd")
    assert named(viewer, CHANNEL_WHO) == "Example Network Ltd"

    # Adopting twice in a row replaces the previous adoption cleanly.
    press(conversation.get_by_role("button", name="Register lookup"))
    register = page.get_by_role("dialog", name="Register lookup")
    press(
        register_row(register, "Example Council").get_by_role(
            "button", name="Use as name...", exact=True
        )
    )
    naming = page.get_by_role("dialog").filter(has_text="Name 451000000 on Channel")
    expect(naming.get_by_role("textbox", name="Name")).to_have_value("Example Council")
    press(naming.get_by_role("button", name="Save", exact=True))
    expect(conversation.locator(".channel-name")).to_have_text("Example Council")
    assert named(viewer, CHANNEL_WHO) == "Example Council"

    # The same register row can pre-fill a talkgroup name, still with explicit Save.
    press(panel.locator(".conversation").get_by_role("button", name="Register lookup"))
    register = page.get_by_role("dialog", name="Register lookup")
    press(
        register_row(register, "Example Council").get_by_role(
            "button", name="Use as talkgroup name...", exact=True
        )
    )
    naming = page.get_by_role("dialog").filter(has_text="Name EX-TG-Lamp")
    expect(naming.get_by_role("textbox", name="Name")).to_have_value("Example Council")
    press(naming.get_by_role("button", name="Cancel", exact=True))

    # The saved channel name appears on conversation cards and individual call rows.
    visit(page, viewer, "#/calls?freq=451000000")
    settled(page)
    expect(page.locator(f"#view .rows .conv[data-keys~='{three}']")).to_contain_text(
        "Example Council"
    )
    visit(page, viewer, "#/calls?tab=calls&freq=451000000")
    settled(page)
    expect(page.locator(f"#view .rows [data-key='{three}']")).to_contain_text("Example Council")

    # Adopting from the Trunked channels table refreshes the row at once, and Undo reverts it.
    dates = {"from": (calls.SIX - timedelta(minutes=10)).isoformat(), "to": calls.DAY.isoformat()}
    visit(
        page,
        viewer,
        "#/trunked?" + urlencode(dates | {"tab": "channels", "freq": CHANNEL_HZ}),
    )
    table = page.get_by_role("table", name="Trunked channels")
    expect(table).to_be_visible()
    row = table.locator("tbody tr").filter(has_text="451.000 MHz")
    expect(row).to_have_count(1)
    expect(row).to_contain_text("Example Council")
    press(row.get_by_role("button", name="Register lookup"))
    register = page.get_by_role("dialog", name="Register lookup")
    press(
        register_row(register, "Example Network Ltd").get_by_role(
            "button", name="Use as name...", exact=True
        )
    )
    naming = page.get_by_role("dialog").filter(has_text="Name 451000000 on Channel")
    expect(naming.get_by_role("textbox", name="Name")).to_have_value("Example Network Ltd")
    press(naming.get_by_role("button", name="Save", exact=True))
    expect(row).to_contain_text("Example Network Ltd")
    expect(row).not_to_contain_text("Example Council")
    assert named(viewer, CHANNEL_WHO) == "Example Network Ltd"

    toast = page.locator("#toast")
    press(toast.get_by_role("button", name="Undo", exact=True))
    expect(toast).to_contain_text("1 of 1 undone")
    expect(row).to_contain_text("Example Council")
    expect(row).not_to_contain_text("Example Network Ltd")
    assert named(viewer, CHANNEL_WHO) == "Example Council"


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)

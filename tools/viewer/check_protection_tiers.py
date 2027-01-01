"""Invented protection tiers render as distinct badges in every viewer list and the detail drawer."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from playwright.sync_api import Page, expect

from airsweeper import listen_conversations
from tests.viewer import data
from tests.viewer.data import trunked
from tools.viewer.check_search import catch_up, prepare
from tools.viewer.run import Viewer

START = datetime(2025, 12, 1, 10, tzinfo=UTC)
END = START + timedelta(minutes=10)
RANGE = {"from": START.isoformat(), "to": END.isoformat()}
METER = "wmbus::EX-Default-Meter"
TIERS = ("clear", "default_key", "obfuscated", "scrambled", "access_restricted")


def view_url(viewer: Viewer, screen: str) -> str:
    return f"{viewer.url}#/{screen}"


def viewer_url(viewer: Viewer, screen: str) -> str:
    return view_url(viewer, screen)


def _made() -> data.Recording:
    made = data.Recording("protection-tiers", "EX-Receiver", START, data.SENSOR)
    frames = (
        ("clear", {"type": "PHY frame", "marker": "clear"}),
        ("default_key", {"type": "PHY frame", "marker": "default_key", "key_source": "default"}),
        ("obfuscated", {"type": "PHY frame", "marker": "obfuscated", "protection": "obfuscated"}),
        ("scrambled", {"type": "PHY frame", "marker": "scrambled", "protection": "scrambled"}),
        (
            "access_restricted",
            {"type": "PHY frame", "marker": "access_restricted", "access_restricted": True},
        ),
        (
            "encrypted",
            {
                "type": "PHY frame",
                "marker": "header_only",
                "protected": True,
                "encrypted": True,
                "header_only": True,
                "source": 1,
                "command_class": 37,
                "command": 1,
                "message_name": "Binary Switch Set",
                "home": "01020304",
                "routed": True,
            },
        ),
        (
            "sealed",
            {"type": "PHY frame", "marker": "sealed", "protected": True, "encrypted": True},
        ),
    )
    for second, (_, decoded) in enumerate(frames, start=10):
        made.heard("lora", second, decoded=decoded)
    meter = {"scheme": "wmbus", "value": "EX-Default-Meter", "role": "device"}
    made.heard(
        "wmbus",
        20,
        decoded={
            "type": "link and transport header only",
            "security_mode": 5,
            "key_source": "default",
            "protection": "default_key",
            "protected": True,
            "complete": True,
        },
        parties=[meter],
        measurements=[{"name": "energy", "unit": "Wh", "value": 42, "party": meter}],
    )
    made.heard(
        "pocsag",
        30,
        decoded={
            "address": "EX-123",
            "function": 0,
            "speed": 1200,
            "text": "Invented open text",
            "key_source": "default",
            "protection": "default_key",
        },
    )
    made.add(
        "calls",
        "dmr",
        40,
        seconds=4,
        status="audio",
        file="ex-protection-call.mp3",
        slot=1,
        code="CC 1",
        source="EX-A",
        talkgroup="EX-G",
        group=True,
        key_source="default",
        protection="default_key",
        protected=True,
    )
    made.heard(
        "dmr",
        50,
        decoded={
            "type": "control",
            "slot": 1,
            "talkgroup": "EX-G",
            "group": True,
            "source": "EX-A",
            "key_source": "default",
            "protection": "default_key",
            "protected": True,
        },
    )
    return made


def _keys(viewer: Viewer, made: data.Recording) -> dict[str, tuple[str, str]]:
    rows = viewer.pg.execute(
        """SELECT coalesce(e.fields->>'marker',e.fields#>>'{decoded,marker}'),
            e.event_key,replace(r.uid::text,'-','')
        FROM event e JOIN recording r ON r.id=e.recording_id WHERE r.uid=%s""",
        (made.source["uid"][:32],),
    ).fetchall()
    return {name: (key, rec) for name, key, rec in rows if name}


def _exercise(page: Page, viewer: Viewer) -> None:
    made = _made()
    with TemporaryDirectory() as folder:
        trunked.install(viewer.pg, Path(folder), made)
    with viewer.pg.transaction():
        listen_conversations.rebuild(viewer.pg, replica=True)
    viewer.pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO viewer_read")
    prepare(viewer)
    catch_up(viewer)
    keys = _keys(viewer, made)

    # Search lists each tier and filters both ways.
    query = f"type:lora routine:yes from:{START.isoformat()} to:{END.isoformat()}"
    page.goto(viewer_url(viewer, "search") + "?" + urlencode({"q": query}))
    results = page.get_by_role("region", name="Results")
    for label in (
        "Default key",
        "De-whitened",
        "Scrambled",
        "Access restricted",
        "Encrypted · headers only",
    ):
        expect(results.get_by_text(label, exact=True).first).to_be_visible()
    page.goto(
        viewer_url(viewer, "search") + "?" + urlencode({"q": query + " protection:default_key"})
    )
    expect(page.locator("#view .count")).to_have_text("1 item")
    expect(results.get_by_text("Default key", exact=True)).to_be_visible()
    page.goto(
        viewer_url(viewer, "search") + "?" + urlencode({"q": query + " -protection:encrypted"})
    )
    expect(page.locator("#view .count")).to_have_text("5 items")

    # Packets and Messages lists show the same badges, including the default-key meter.
    page.goto(
        viewer_url(viewer, "packets")
        + "?"
        + urlencode({"type": "lora", "protection": "default_key", **RANGE})
    )
    table = page.get_by_role("table", name="Packets", exact=True)
    expect(table.get_by_text("Default key", exact=True)).to_be_visible()
    page.goto(
        viewer_url(viewer, "messages") + "?" + urlencode({"protection": "default_key", **RANGE})
    )
    expect(
        page.get_by_role("table", name="Messages", exact=True).get_by_text(
            "Default key", exact=True
        )
    ).to_be_visible()

    # Devices: the default-key meter stays open and measured, with its badge.
    page.goto(viewer_url(viewer, "devices") + "?" + urlencode({"tab": "meters", **RANGE}))
    expect(page.get_by_text("EX-Default-Meter").first).to_be_visible()
    expect(page.get_by_text("Default key", exact=True).first).to_be_visible()
    page.goto(
        viewer_url(viewer, "devices") + "?" + urlencode({"tab": "meters", "device": METER, **RANGE})
    )
    recent = page.get_by_role("table", name="Recent receptions")
    expect(recent.get_by_role("row", name=re.compile("42 Wh.*Default key"))).to_be_visible()

    # Calls and Trunked radio: conversation card, conversation line and frame badges.
    page.goto(viewer_url(viewer, "calls") + "?" + urlencode({"protection": "default_key", **RANGE}))
    expect(
        page.get_by_role("region", name="Results").get_by_text("Default key", exact=True).first
    ).to_be_visible()
    page.goto(
        viewer_url(viewer, "trunked")
        + "?"
        + urlencode({"tab": "frames", "protection": "default_key", **RANGE})
    )
    expect(
        page.get_by_role("table", name="Frames", exact=True).get_by_text("Default key", exact=True)
    ).to_be_visible()

    # Detail drawer: subtle Clear pill, tier badges and preserved clear outer headers.
    key, rec = keys["header_only"]
    page.goto(viewer_url(viewer, "search") + "?" + urlencode({"q": query, "item": key, "rec": rec}))
    panel = page.get_by_role("complementary", name="Details")
    expect(panel.get_by_text("Encrypted · headers only", exact=True)).to_be_visible()
    expect(
        panel.get_by_text(
            "This frame is encrypted, so only its clear outer headers were kept.", exact=True
        )
    ).to_be_visible()
    page.evaluate("document.querySelectorAll('#panel details').forEach((one) => (one.open = true))")
    expect(panel).to_contain_text("Binary Switch Set")
    expect(panel).to_contain_text("01020304")
    clear_key, clear_rec = keys["clear"]
    page.goto(
        viewer_url(viewer, "search")
        + "?"
        + urlencode({"q": query, "item": clear_key, "rec": clear_rec})
    )
    expect(panel.get_by_text("Clear", exact=True)).to_be_visible()
    default_key, default_rec = keys["default_key"]
    page.goto(
        viewer_url(viewer, "search")
        + "?"
        + urlencode({"q": query, "item": default_key, "rec": default_rec})
    )
    expect(panel.get_by_text("Default key", exact=True)).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    _exercise(page, viewer)


def keyboard(page: Page, viewer: Viewer) -> None:
    _exercise(page, viewer)

"""Prove trunked channel drill-downs, signalling detail, playback and private exports."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data import trunked
from tools.viewer.check_calls import keys, load
from tools.viewer.check_edits import activate
from tools.viewer.check_player import tone, until, watch
from tools.viewer.check_search import catch_up, prepare, visit
from tools.viewer.run import Viewer

SOUND = True
DATE = {"from": trunked.START.isoformat(), "to": trunked.END.isoformat()}
EXPORT = {
    "from": (trunked.START + timedelta(seconds=95)).isoformat(),
    "to": (trunked.START + timedelta(seconds=130)).isoformat(),
}


def address(**filters: str) -> str:
    return "#/trunked?" + urlencode(filters)


def query(page: Page) -> dict[str, list[str]]:
    fragment = urlsplit(page.url).fragment
    return parse_qs(fragment.split("?", 1)[1] if "?" in fragment else "")


def initialise(viewer: Viewer) -> str:
    with TemporaryDirectory() as scratch:
        trunked.fill(viewer.pg, Path(scratch))
    prepare(viewer)
    made = trunked.recording("ex-trunked-radio")
    made.heard(
        "dmr",
        100,
        decoded={
            "type": "channel grant",
            "opcode": "3",
            "service": "test service",
            "colour": 4,
            "network": 72,
            "site": 6,
            "manufacturer": "Example",
            "channel": 12,
            "grant_slot": 1,
            "slot": 2,
            **trunked.GROUP_FIELDS,
        },
    )
    made.heard(
        "dmr",
        101,
        decoded={
            "type": "control",
            "opcode": "SLC",
            "service": "short link control",
            "colour": 4,
            **trunked.GROUP_FIELDS,
        },
    )
    made.heard("nxdn-data", 102, channel=1, decoded={"type": "control", "ran": 19, "site": 4})
    made.heard(
        "tetra",
        103,
        channel=2,
        decoded={"type": "control", "mcc": 1, "mnc": 2, "location_area": 3, "colour_code": 7},
    )
    made.add(
        "calls",
        "dmr",
        110,
        channel=0,
        slot=1,
        seconds=4,
        status="audio",
        file="ex-radio-clear.mp3",
        **trunked.GROUP_FIELDS,
    )
    made.add(
        "calls",
        "dmr",
        120,
        channel=0,
        slot=2,
        seconds=3,
        encrypted="yes",
        status="encrypted",
        text=trunked.HIDDEN,
        **trunked.GROUP_FIELDS,
    )
    assert viewer.audio
    tone(viewer.audio / "ex-radio-clear.mp3", 0.7, pitch=450)
    load(viewer, made)
    clear = keys(viewer)["ex-radio-clear.mp3"]
    viewer.pg.execute(
        """INSERT INTO radio.transcript(event_key,model,version,state,text,attempts,priority,
           settings,run_started,source,digest)
           VALUES (%s,'example','1','done','Invented radio words',1,1,'{}',now(),
           'example','example')""",
        (clear,),
    )
    catch_up(viewer)
    return clear


def download(page: Page, press, control, filename: str) -> list[dict]:
    with page.expect_download() as pending:
        press(control)
    saved = pending.value
    assert saved.suggested_filename == filename
    return json.loads(Path(saved.path()).read_text())


def close_player(page: Page) -> None:
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0)


def exercise(page: Page, viewer: Viewer, keys_only: bool) -> None:
    clear = initialise(viewer)
    press = activate(page, viewer, keys_only, most=400)

    visit(page, viewer, address(**DATE))
    chart = page.get_by_role("figure", name="Busiest channels")
    bar = chart.get_by_role("link", name=re.compile(r"^450\.000 MHz · DMR:"))
    expect(bar).to_be_visible()
    press(bar)
    activity = page.get_by_role("table", name="Activity timeline")
    expect(activity).to_be_visible()
    params = query(page)
    assert params["tab"] == ["timeline"]
    assert params["freq"] == ["450000000"] and params["system"] == ["DMR"]

    quick = page.get_by_role("navigation", name="Activity quick switch")
    expect(quick.get_by_role("link", name="All activity", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    audio = page.get_by_role("region", name="Channel audio")
    expect(audio).to_contain_text("1 playable call")
    expect(audio.get_by_role("link", name="Open in Calls", exact=True)).to_be_visible()
    watch(page)
    press(audio.get_by_role("button", name="Play calls", exact=True))
    until(page, "key => window.starts[0]?.[0] === key", arg=clear)
    close_player(page)

    counts = page.get_by_role("group", name="Activity counts")
    expect(counts).to_be_visible()
    press(counts.get_by_role("link", name=re.compile(r"^Grant \(\d+\)$")))
    expect(activity.get_by_role("row").filter(has_text="Grant").first).to_be_visible()
    assert query(page)["activity"] == ["grant"]
    expect(activity.get_by_role("row").filter(has_text="Call")).to_have_count(0)

    expect(audio).to_contain_text("1 playable call")
    watch(page)
    with page.expect_request(
        lambda request: "/api/v1/trunked/items" in request.url and "kind=call" in request.url
    ) as pending:
        press(audio.get_by_role("button", name="Play calls", exact=True))
    played = parse_qs(urlsplit(pending.value.url).query)
    assert played["kind"] == ["call"]
    assert "activity" not in played and "frame" not in played
    until(page, "key => window.starts[0]?.[0] === key", arg=clear)
    expect(audio.get_by_role("status")).to_contain_text("Playing 1 call.")
    close_player(page)

    press(quick.get_by_role("link", name="Voice calls", exact=True))
    expect(quick.get_by_role("link", name="Voice calls", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    expect(activity).to_be_visible()
    assert query(page)["kind"] == ["call"]
    assert "activity" not in query(page) and "frame" not in query(page)
    expect(activity.get_by_role("row").filter(has_text="Call").first).to_be_visible()
    expect(activity.get_by_role("row").filter(has_text="channel grant")).to_have_count(0)
    clear_row = activity.get_by_role("row").filter(has_text="Invented radio words")
    expect(clear_row).to_be_visible()
    watch(page)
    press(clear_row.get_by_role("button", name="Play", exact=True))
    until(page, "key => window.starts[0]?.[0] === key", arg=clear)
    close_player(page)

    press(quick.get_by_role("link", name="All activity", exact=True))
    expect(quick.get_by_role("link", name="All activity", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    assert all(name not in query(page) for name in ("kind", "activity", "frame"))
    expect(activity.get_by_role("row").filter(has_text="Opcode 3").first).to_be_visible()
    press(quick.get_by_role("link", name="Control frames", exact=True))
    frames = page.get_by_role("table", name="Frames", exact=True)
    expect(frames).to_be_visible()
    assert query(page)["tab"] == ["frames"]
    assert all(name not in query(page) for name in ("kind", "activity", "frame"))
    for text in (
        "Opcode 3",
        "Service test service",
        "Colour 4",
        "Network 72",
        "Site 6",
        "Manufacturer Example",
        "Opcode SLC",
        "short link control",
    ):
        expect(frames).to_contain_text(text)

    frame_counts = page.get_by_role("group", name="Frame type counts")
    expect(frame_counts).to_be_visible()
    press(frame_counts.get_by_role("link", name=re.compile(r"^channel grant \(\d+\)$")))
    expect(frames.get_by_role("row").filter(has_text="channel grant").first).to_be_visible()
    assert query(page)["frame"] == ["channel grant"]
    press(quick.get_by_role("link", name="All activity", exact=True))
    expect(activity).to_be_visible()
    assert query(page)["tab"] == ["timeline"]
    assert all(name not in query(page) for name in ("kind", "activity", "frame"))
    expect(activity.get_by_role("row").filter(has_text="Opcode 3").first).to_be_visible()
    expect(activity.get_by_role("row").filter(has_text="Call").first).to_be_visible()

    visit(page, viewer, address(tab="frames", **DATE))
    frames = page.get_by_role("table", name="Frames", exact=True)
    expect(frames).to_contain_text("Network 19")
    expect(frames).to_contain_text("Network 1:2")
    expect(frames).to_contain_text("Site 3")
    expect(frames).to_contain_text("Colour 7")

    visit(page, viewer, address(tab="channels", **DATE))
    channels = page.get_by_role("table", name="Trunked channels")
    expect(channels.get_by_role("columnheader", name="Calls", exact=True)).to_be_visible()
    expect(
        channels.get_by_role("columnheader", name="Unencrypted calls", exact=True)
    ).to_be_visible()
    row = channels.get_by_role("row").filter(
        has=page.get_by_role("link", name="450.000 MHz", exact=True)
    )
    expect(row).to_contain_text("DMR")
    expect(row.get_by_role("cell").nth(2)).to_have_text("4")
    expect(row.get_by_role("cell").nth(7)).to_have_text("2")
    expect(row.get_by_role("link", name="Timeline for 450.000 MHz", exact=True)).to_be_visible()
    expect(row.get_by_role("link", name="Frames for 450.000 MHz", exact=True)).to_be_visible()
    expect(row.get_by_role("link", name="Open in Calls: 450.000 MHz", exact=True)).to_be_visible()
    press(row.get_by_role("link", name="450.000 MHz", exact=True))
    expect(page.get_by_role("table", name="Activity timeline")).to_be_visible()
    params = query(page)
    assert params["tab"] == ["timeline"] and params["freq"] == ["450000000"]

    visit(page, viewer, address(tab="channels", talkgroup="EX-Group", **DATE))
    channels = page.get_by_role("table", name="Trunked channels")
    row = channels.get_by_role("row").filter(
        has=page.get_by_role("link", name="450.000 MHz", exact=True)
    )
    expect(row).to_be_visible()
    href = row.get_by_role("link", name="Open in Calls: 450.000 MHz", exact=True).get_attribute(
        "href"
    )
    assert href
    calls = parse_qs(urlsplit(href).fragment.split("?", 1)[1])
    assert calls["id"] == ["EX-Group"]
    assert calls["freq"] == ["450000000"]
    assert calls["from"] == [DATE["from"]] and calls["to"] == [DATE["to"]]

    visit(
        page,
        viewer,
        address(tab="timeline", freq="450000000", system="DMR", talkgroup="EX-Group", **DATE),
    )
    audio = page.get_by_role("region", name="Channel audio")
    expect(audio).to_contain_text("1 playable call")
    href = audio.get_by_role("link", name="Open in Calls", exact=True).get_attribute("href")
    assert href
    assert parse_qs(urlsplit(href).fragment.split("?", 1)[1])["id"] == ["EX-Group"]

    visit(page, viewer, address(tab="channels", group=trunked.GROUP, radio=trunked.RADIO, **DATE))
    channels = page.get_by_role("table", name="Trunked channels")
    row = channels.get_by_role("row").filter(
        has=page.get_by_role("link", name="450.000 MHz", exact=True)
    )
    expect(row).to_be_visible()
    href = row.get_by_role("link", name="Open in Calls: 450.000 MHz", exact=True).get_attribute(
        "href"
    )
    assert href
    assert parse_qs(urlsplit(href).fragment.split("?", 1)[1])["id"] == [
        trunked.GROUP,
        trunked.RADIO,
    ]

    visit(page, viewer, address(tab="timeline", group=trunked.GROUP, **EXPORT))
    expect(page.get_by_role("table", name="Activity timeline")).to_be_visible()
    export = page.get_by_role("group", name="Export activity timeline")
    expect(export).to_be_visible()
    plain = download(
        page,
        press,
        export.get_by_role("button", name="Export JSON", exact=True),
        "trunked-activity.json",
    )
    assert plain
    assert all(not {"snippet", "from", "to", "detail", "opcode"} & row.keys() for row in plain)
    checkbox = page.get_by_label("Include identities, signalling and call text")
    press(checkbox)
    expect(checkbox).to_be_checked()
    full = download(
        page,
        press,
        export.get_by_role("button", name="Export JSON", exact=True),
        "trunked-activity.json",
    )
    assert trunked.HIDDEN not in json.dumps(full)
    clear_row = next(row for row in full if row.get("kind") == "call" and not row["encrypted"])
    assert "Invented radio words" in clear_row["snippet"]
    assert "dmr-radio::EX-Handset" in clear_row["from"]
    assert "dmr-group::EX-Group" in clear_row["to"]
    assert "EX-Handset" in clear_row["from_label"]
    encrypted = next(row for row in full if row.get("kind") == "call" and row["encrypted"])
    assert encrypted["snippet"] is None
    grant = next(row for row in full if row.get("opcode") == "3")
    assert (grant["service"], grant["network"], grant["site"]) == ("test service", "72", "6")
    assert "Manufacturer Example" in grant["detail"]
    assert any(row.get("opcode") == "SLC" for row in full)

    visit(page, viewer, address(tab="handsets", **DATE))
    expect(page.get_by_role("table", name="Handset activity")).to_be_visible()
    handsets = page.get_by_role("group", name="Export Handsets")
    expect(handsets).to_be_visible()
    plain = download(
        page,
        press,
        handsets.get_by_role("button", name="Export JSON", exact=True),
        "trunked-handsets.json",
    )
    assert plain and all("who" not in row for row in plain)
    identities = page.get_by_label("Include identities in export")
    press(identities)
    expect(identities).to_be_checked()
    full = download(
        page,
        press,
        handsets.get_by_role("button", name="Export JSON", exact=True),
        "trunked-handsets.json",
    )
    assert any(row.get("who") == trunked.RADIO for row in full)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys_only=True)

"""Play the two saved receptions of one invented call without substituting a copy."""

import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data import calls
from tools.viewer.check_calls import load
from tools.viewer.check_edits import activate
from tools.viewer.check_player import reaches, tone
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True
SOUND = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    load(viewer, *calls.recordings()[:2])
    prepare(viewer)
    assert viewer.audio
    for name, pitch in (("two", 340), ("copy", 620)):
        tone(viewer.audio / f"ex-lamp-{name}.mp3", 12, pitch=pitch)
    # Use the same UID constraint as the monthly search copy, which allows a
    # full event key to occur once per recording.
    viewer.pg.execute(
        "DROP INDEX radio.event_uid; CREATE UNIQUE INDEX event_uid ON radio.event(uid,recording_id)"
    )
    [(key, original)] = viewer.pg.execute("""SELECT e.event_key,r.uid FROM radio.call c
        JOIN radio.event e ON e.id=c.event_id JOIN radio.recording r ON r.id=e.recording_id
        WHERE c.mp3 LIKE '%ex-lamp-two.mp3'""").fetchall()
    [(copied,)] = viewer.pg.execute(
        """UPDATE radio.event e SET uid=a.uid,event_key_bytes=a.event_key_bytes
        FROM radio.call c,radio.event a,radio.recording r WHERE c.event_id=e.id
        AND r.id=e.recording_id AND c.mp3 LIKE %s AND a.event_key=%s
        RETURNING r.uid""",
        ("%ex-lamp-copy.mp3", key),
    ).fetchall()
    assert original != copied
    item = f"{viewer.url}api/v1/items/{key}"
    order = [copied.hex, original.hex]
    site = urlsplit(viewer.url)
    headers = {"Origin": f"{site.scheme}://{site.netloc}"}
    copies = f"{item}/receptions?recording={order[0]}"
    options = page.request.get(copies)
    assert options.ok, options.text()
    refs = [{"key": row["key"], "recording": row["recording"]} for row in options.json()["items"]]
    assert len(refs) == 2
    # The ordinary scan may follow this preference, but the saved list still
    # names the unpreferred reception first.
    chose = page.request.post(
        copies, headers=headers, data={"items": refs, "choice": {"key": key, "recording": order[1]}}
    )
    assert chose.ok, chose.text()
    assert page.request.get(copies).json()["decided"]
    saved = page.request.post(
        viewer.url + "api/v1/collections",
        headers=headers,
        data={
            "name": "Bench copies",
            "items": [
                {"key": key, "recording": rec, "verified": None, "evidence": ""} for rec in order
            ],
        },
    )
    assert saved.ok, saved.text()
    visit(page, viewer, f"#/collections?id={saved.json()['id']}")
    press = activate(page, viewer, keys)
    with page.expect_response(
        lambda response: response.url.split("?")[0] == item + "/conversation"
    ) as first:
        press(page.get_by_role("button", name="Play all calls"))
    assert first.value.ok, first.value.text()
    address = parse_qs(urlsplit(first.value.url).query)
    assert address.get("recording") == [order[0]], (
        "Collection playback lost the saved recording address"
    )
    media = page.locator("#player audio")
    expect(media).to_have_attribute("data-source", re.compile(rf"/audio\?recording={order[0]}$"))
    reaches(page, 0.1)
    press(page.get_by_role("button", name="Next call"))
    expect(media).to_have_attribute("data-source", re.compile(rf"/audio\?recording={order[1]}$"))
    reaches(page, 0.1)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)

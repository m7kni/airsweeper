"""Read model quality from a conversation card and hear a timed segment in the viewer."""

from playwright.sync_api import Locator, Page, expect
from psycopg.types.json import Jsonb

from tests.viewer.data import calls
from tools.viewer.check_calls import card, keys, line, load
from tools.viewer.check_player import tone
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer

SOUND = True
MISSING = "invented failure detail"
RESTRICTED = "invented restricted words"


def exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    load(viewer, *calls.recordings())
    key = keys(viewer)
    calls.transcripts(viewer.pg, key)
    done, legacy, failed = (key[f"ex-lamp-{part}.mp3"] for part in ("three", "two", "one"))
    shut = key["encrypted-skip"]
    parts = [
        {"start": 0, "end": 0.5, "text": "bring the", "confidence": 0},
        {"start": 0.5, "end": 1, "text": "lantern", "confidence": None},
        {"start": 1, "end": 3.75, "text": "to EX-Mill", "confidence": 0.625},
    ]
    viewer.pg.execute(
        "UPDATE radio.transcript SET score=0,segments=%s WHERE event_key=%s", (Jsonb(parts), done)
    )
    viewer.pg.execute(
        "UPDATE radio.transcript SET failure=%s WHERE event_key=%s", (MISSING, failed)
    )
    for call, text, score in ((legacy, "open the gate", None), (shut, RESTRICTED, 9)):
        viewer.pg.execute(
            """INSERT INTO radio.transcript(event_key,model,version,state,text,segments,score,
                attempts,priority,settings,run_started,source,digest)
            VALUES(%s,'model-a','1','done',%s,%s,%s,1,1,'{}',now(),'example','example')""",
            (call, text, Jsonb([{"start": 0, "end": 2, "text": text}]), score),
        )
    prepare(viewer)
    assert viewer.audio
    tone(viewer.audio / "ex-lamp-three.mp3", 4)
    page.clock.set_fixed_time(calls.DAY)

    def activate(control: Locator) -> None:
        if keyboard_only:
            viewer.tab_to(page, control, most=300)
            page.keyboard.press("Enter")
        else:
            control.click()

    # Limit the match to the scored call, even though the conversation begins earlier.
    visit(page, viewer, "#/calls?q=has%3Atranscript&from=2025-07-10T17%3A00%3A00Z")
    settled(page)
    result = card(page, done)
    expect(result).to_be_visible()
    score_label = result.locator(".confidence-pill")
    expect(score_label).to_be_visible()
    expect(score_label).to_have_text("Confidence 0")
    expect(score_label).to_have_attribute(
        "title", "Opening call: Transcript score 0 (model-a, version 1)"
    )
    assert score_label.is_visible(), "Opening call quality is missing from the conversation card"
    expect(page.locator("#view").get_by_text("not probabilities", exact=False)).to_be_visible()
    activate(result.locator("[data-open]"))

    turn = line(page, done)
    expect(turn).to_have_attribute("aria-current", "true")
    score = turn.locator(".confidence-pill").first
    expect(score).to_have_text("Confidence 0")
    expect(score).to_have_attribute("title", "Transcript score 0 (model-a, version 1)")
    expect(page.locator("#panel").get_by_text("not probabilities", exact=False)).to_be_visible()
    for part, description, label in zip(
        parts,
        ("Segment confidence 0", "Segment confidence not reported", "Segment confidence 0.625"),
        ("Confidence 0", "Confidence n/a", "Confidence 0.625"),
        strict=True,
    ):
        badge = turn.locator(f".segment-pill[title='{description}']")
        expect(badge).to_have_text(label)
        expect(
            turn.get_by_role("button", name=part["text"], exact=True)
        ).to_have_accessible_description(description)
    old = line(page, legacy)
    expect(old.get_by_role("button", name="open the gate")).to_be_visible()
    expect(old).not_to_contain_text("Transcript score")
    expect(old).not_to_contain_text("Segment confidence")
    expect(line(page, failed)).to_contain_text("Transcript failed")
    expect(line(page, failed)).not_to_contain_text(MISSING)

    segment = turn.get_by_role("button", name="to EX-Mill", exact=True)
    activate(segment)
    expect(segment).to_have_attribute("aria-current", "true")

    visit(page, viewer, "#/calls?field.status=encrypted-skip&from=2025-07-10T00:00Z")
    result = card(page, shut)
    expect(result).to_contain_text("Encrypted")
    expect(result).not_to_contain_text(RESTRICTED)
    expect(result).not_to_contain_text("Transcript score")
    activate(result.locator("[data-open]"))
    withheld = line(page, shut)
    expect(withheld).to_be_visible()
    expect(withheld).not_to_contain_text(RESTRICTED)
    expect(withheld).not_to_contain_text("Transcript score")
    expect(withheld).not_to_contain_text("Segment confidence")


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=True)

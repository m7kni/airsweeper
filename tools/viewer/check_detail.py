"""The details of an item: everything once, filters from values, states, copying and links."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from playwright.sync_api import Browser, Locator, Page, Route, expect

from airsweeper.viewer import migrate
from airsweeper.viewer.db import Database
from airsweeper.viewer.refresh import media
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_edits import digest
from tests.viewer.test_media_catalogue import CENTRE, FAINT, SECRET, message
from tests.viewer.test_signal import HIDDEN, Bench, Cut
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, rows, settled, shown
from tools.viewer.run import HEIGHT, WIDTH, Viewer, launch

# A name that leads here. As on a home network, the browser then has no clipboard API.
HOME = "192.0.2.10"
NESTED = {"length": 12, "flags": {"last": False}, "ports": [7, 9]}


def viewer_settings(_folder: Path, _pg: Any) -> str:
    """Serve the clipboard check at its simulated home network address too."""
    return f"hosts = ['{HOME}']\n"


def _pick(viewer: Viewer, where: str) -> tuple[str, str]:
    row = viewer.pg.execute(
        f"""SELECT e.event_key,r.uid FROM event e JOIN recording r ON r.id=e.recording_id
        LEFT JOIN document d ON d.event_id=e.id WHERE {where} ORDER BY e.t,e.uid LIMIT 1"""
    ).fetchone()
    assert row, where
    key, uid = row
    assert isinstance(uid, UUID)
    return key, uid.hex


def _message(viewer: Viewer) -> tuple[str, str]:
    """A message with nested fields, corrected bits, bytes and a correction by the owner."""
    key, recording = _pick(viewer, "d.text LIKE 'Test 7:%'")
    more = {"header": NESTED, "corrected_bits": 2, "certainty": "uncertain"}
    more |= {"alternatives": [{"text": "Another reading"}]}
    viewer.pg.execute(
        """UPDATE event SET fields=jsonb_set(fields,'{decoded}',(fields->'decoded')||%s::jsonb),
            raw=decode(%s,'hex') WHERE event_key=%s""",
        (json.dumps(more), bytes(range(40)).hex(), key),
    )
    viewer.pg.execute(
        "UPDATE decoder SET version=%s WHERE name='example-pocsag'", ("0123456789abcdef" * 4,)
    )
    with viewer.pg.transaction():
        migrate.apply(viewer.pg, "edit")
    viewer.pg.execute(f"GRANT USAGE ON SCHEMA viewer TO {servers.READER}")
    viewer.pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA viewer TO {servers.READER}")
    viewer.pg.execute(
        """WITH i AS (INSERT INTO viewer.item(key,recording,kind,freq_hz,t,alone,event)
            SELECT event_key,%s,'message',freq_hz,t,true,id FROM event WHERE event_key=%s
            RETURNING id)
        INSERT INTO viewer.edit(kind,subject,source,item,value)
        SELECT 'correction','function','hand',id,'77'::jsonb FROM i
        UNION ALL SELECT 'correction','origin','hand',i.id,to_jsonb(r.path) FROM i,recording r
            WHERE r.uid=%s""",
        (recording, key, recording),
    )
    return key, recording


def _direct(viewer: Viewer) -> list[tuple[str, str]]:
    """A message and a call from one radio to another. The invented data has only groups."""
    # Two radios of their own, so that a search for the one called finds just these two.
    viewer.pg.execute("INSERT INTO party(scheme,value) VALUES('dmr-radio','EX-190')")
    made = []
    for where in ("e.kind='message'", "e.kind='call' AND NOT e.encrypted"):
        item = _pick(
            viewer,
            f"""{where} AND EXISTS(SELECT FROM event_party x JOIN party p ON p.id=x.party_id
                WHERE x.event_id=e.id AND x.role='group' AND p.value='EX-TG8')""",
        )
        viewer.pg.execute(
            """UPDATE event_party SET role='receiver',
                party_id=(SELECT id FROM party WHERE scheme='dmr-radio' AND value='EX-190')
            WHERE role='group' AND event_id=(SELECT id FROM event WHERE event_key=%s)""",
            (item[0],),
        )
        made.append(item)
    return made


def _addressed(page: Page, viewer: Viewer, direct: list[tuple[str, str]]) -> None:
    """The panel, the rows and the identities have one name for whom an item was for."""
    for item in direct:
        panel = _open(page, viewer.url, item)
        about = panel.locator("section", has_text="Radios and devices").locator("dl")
        expect(about.locator("dt")).to_have_text(["Sender", "Recipient"])
        expect(panel.get_by_text("Receiver", exact=True)).to_have_count(0)
    # A radio can be both sender and relay. The names belong beside both roles.
    viewer.pg.execute(
        """INSERT INTO event_party(event_id,party_id,role,t)
        SELECT x.event_id,x.party_id,'relay',x.t FROM event_party x JOIN event e ON e.id=x.event_id
        WHERE e.event_key=%s AND x.role='sender'""",
        (direct[0][0],),
    )
    panel = _open(page, viewer.url, direct[0])
    people = panel.locator("section", has_text="Radios and devices")
    expect(people.locator("dd")).to_have_count(2)
    expect(people).to_contain_text("Relay")
    first, second = people.locator("dd").evaluate_all(
        "(cells) => cells.map(cell => cell.getBoundingClientRect().left)"
    )
    assert first == second, "Multiple roles pushed one identity into the label column"
    pager = viewer.pg.execute("SELECT min(value) FROM party WHERE scheme='pocsag'").fetchone()
    assert pager
    for who, name, scheme in (
        ("dmr-radio::EX-190", "recipient", "DMR radio"),
        (f"pocsag::{pager[0]}", "pager", "POCSAG pager"),
    ):
        page.goto("about:blank")
        page.goto(f"{viewer.url}#/search?id={who}&role=receiver")
        settled(page)
        expect(rows(page).first.locator(".why")).to_contain_text(f": {name} on {scheme}")
        if name == "recipient":
            assert sorted(shown(page)) == sorted(key for key, _ in direct)
        expect(page.locator(".who li")).to_have_text([re.compile(f"^As {name}: ")])
        said = page.locator("#view .results, #view .who").all_inner_texts()
        assert "receiver" not in " ".join(said).lower().replace("ex-receiver", ""), said


def _open(page: Page, url: str, item: tuple[str, str], screen: str = "calls") -> Locator:
    page.goto("about:blank")  # an address that differs only after "#" would not load the page
    page.goto(f"{url}#/{screen}?item={item[0]}&rec={item[1]}")
    panel = page.locator("#panel")
    expect(panel.locator("section", has_text="Payload check")).to_be_visible()
    expect(panel.get_by_text("Stored spectrum")).to_be_attached()
    return panel


def _unfold(panel: Locator) -> str:
    panel.evaluate("p => p.querySelectorAll('details').forEach((one) => (one.open = true))")
    more = panel.get_by_role("button", name="Show all")
    while more.count():
        more.first.click()
    return panel.inner_text()


def _complete(page: Page, panel: Locator, item: tuple[str, str]) -> None:
    """Every part of the reply is on the page, as often as the reply has it."""
    text = _unfold(panel)
    inventory = page.evaluate(
        """async ([key, recording]) => {
          const { words } = await import('/panel/shared/item.js');
          const reply = await fetch(`/api/v1/items/${key}?recording=${recording}`).then((r) => r.json());
          const found = [];
          const walk = (one) => {
            if (Array.isArray(one)) one.forEach(walk);
            else if (one && typeof one === 'object') {
              if ('label' in one && ('value' in one || 'hidden' in one)) {
                found.push([one.label, one.hidden || (one.value === null ? 'length unknown' : words(one))]);
              } else Object.values(one).forEach(walk);
            }
          };
          walk(reply);
          return {
            parts: found.concat(reply.identities.map((one) => [null, one.name || one.value]),
              reply.texts.map((one) => [null, one.text])),
            people: reply.identities.length,
            observation: reply.call_observation,
          };
        }""",
        list(item),
    )
    parts = inventory["parts"]
    assert len(parts) > 12
    for label, value in parts:
        assert value in text, f"{label}: {value} is not shown"
    # The conversation has a reply of its own, and check_calls.py looks at it.
    lines = panel.locator("dt").count() - panel.locator(".conversation dt").count()
    # The key, and each identity, has a line too. So have the five states, and each empty check.
    empty = panel.get_by_text("not given by the decoder").count()
    shown = len([one for one in parts if one[0]])
    observed = _observed(page, panel, inventory.get("observation") or {})
    assert lines == shown + inventory["people"] + 1 + 5 + empty + observed, (
        "something is shown twice or not at all"
    )


def _observed(page: Page, panel: Locator, observation: dict[str, Any]) -> int:
    """Count only facts the API supplied, and require exactly one visible value for each."""
    available = observation.get("observed_available")
    encrypted = observation.get("observed_encrypted")
    expected = {
        "Audio observation": {
            True: "Audio available when observed",
            False: "Audio unavailable when observed",
        }.get(available),
        "Encryption observed": {True: "Yes", False: "No"}.get(encrypted),
        "Restriction": "Restricted" if observation.get("restricted") else None,
        "Observation history": "Imported without call observations"
        if observation.get("historical_reason") == "accepted_without_observations"
        else None,
    }
    for label, value in expected.items():
        term = page.locator("dt").and_(page.get_by_text(label, exact=True))
        expect(panel.locator(term), label).to_have_count(int(value is not None))
        if value is not None:
            cell = panel.locator("dl > div", has=term).locator("dd")
            expect(cell, label).to_be_visible()
            expect(cell, label).to_have_text(value)
    return sum(value is not None for value in expected.values())


def _legacy_call(page: Page, viewer: Viewer, item: tuple[str, str]) -> None:
    """An older API still shows the decoder fields without inventing observation status."""
    match = re.compile(rf"/api/v1/items/{item[0]}\?")

    def legacy(route: Route) -> None:
        response = route.fetch()
        item_reply = response.json()
        item_reply.pop("call_metadata")
        item_reply.pop("call_observation")
        route.fulfill(response=response, json=item_reply)

    page.route(match, legacy)
    try:
        _complete(page, _open(page, viewer.url, item), item)
    finally:
        page.unroute(match, legacy)


def _states(page: Page) -> None:
    """Each state has its own words and picture. No single item has all of them."""
    made = page.evaluate(
        """async () => {
          const { state } = await import('/panel/raw.js');
          const names = ['available', 'never', 'left_out', 'waiting', 'missing', 'offline', 'not_available'];
          return names.map((name) => state('Audio', { state: name }))
            .map((el) => [el.querySelector('dd').textContent, el.querySelector('svg').innerHTML]);
        }"""
    )
    assert [text for text, _ in made] == [
        "Available",
        "Never captured",
        "Left out by policy",
        "Waiting",
        "Missing",
        "Storage offline",
        "Not available yet",
    ]


def _state(panel: Locator, label: str) -> Locator:
    return panel.locator("dl > div", has=panel.page.get_by_text(label, exact=True)).last


def _apart(browser: Browser, work: Callable[[Page], None], blocked: bool = False) -> None:
    """Run work once in a browser profile of its own."""
    with browser.new_context(viewport={"width": WIDTH, "height": HEIGHT}) as context:
        lost: list[str] = []
        context.on(
            "requestfailed", lambda request: lost.append(request.failure or "unknown failure")
        )
        context.set_default_timeout(5000)
        if blocked:
            context.add_init_script("document.execCommand = () => false")
        try:
            work(context.new_page())
        except Exception as error:
            for fault in lost:
                error.add_note(f"also: {fault}")
            raise
        # A navigation or download may abort the page's own request, as in the main runner.
        faults = [fault for fault in lost if fault != "net::ERR_ABORTED"]
        assert not faults, "; ".join(faults)


def _copying(page: Page, viewer: Viewer, item: tuple[str, str]) -> None:
    """On a plain home network address: allowed, then blocked."""
    running = page.context.browser
    assert running
    args = [f"--host-resolver-rules=MAP {HOME} 127.0.0.1"]
    with launch(running.browser_type, args=args) as browser:
        _apart(browser, lambda other: _copy(other, viewer, item, blocked=False))
        _apart(browser, lambda other: _copy(other, viewer, item, blocked=True), blocked=True)


def _copy(page: Page, viewer: Viewer, item: tuple[str, str], *, blocked: bool) -> None:
    raw = bytes(range(40))
    panel = _open(page, f"http://{HOME}:{urlsplit(viewer.url).port}/", item)
    assert page.evaluate("[isSecureContext, typeof navigator.clipboard]") == [False, "undefined"]
    _unfold(panel)
    panel.get_by_role("button", name="Copy bytes").click()
    status = panel.get_by_role("status")
    if blocked:
        expect(status).to_contain_text("Not copied")
        chosen = page.evaluate("getSelection().toString()")
        assert bytes.fromhex(chosen) == raw, "the bytes are not selected"
        with page.expect_download() as wait:
            panel.get_by_role("button", name="Download bytes").click()
        assert wait.value.path().read_bytes() == raw
        return
    expect(status).to_have_text("Copied.")
    page.locator("#topq").focus()
    page.keyboard.press("ControlOrMeta+v")
    expect(page.locator("#topq")).to_have_value(raw.hex())


def _query(page: Page) -> tuple[str, str]:
    path, _, query = urlsplit(page.url).fragment.partition("?")
    assert path == "/search"
    found = parse_qs(query)
    return found["q"][0], found["item"][0]


def _from_rows(page: Page, viewer: Viewer) -> None:
    """A row that is on the page opens its item, by each way that leads to rows."""

    def first() -> None:
        settled(page)
        row = rows(page).first
        key = shown(page)[0]
        row.click()
        panel = page.locator("#panel")
        expect(panel.get_by_text("Stored spectrum")).to_be_attached()
        expect(panel.locator("section", has_text="Payload check")).to_be_visible()
        address = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
        [(recording,)] = viewer.pg.execute(
            "SELECT r.uid FROM event e JOIN recording r ON r.id=e.recording_id WHERE e.event_key=%s",
            (key,),
        )
        assert (address["item"], address["rec"]) == ([key], [recording.hex])
        _unfold(panel)
        expect(panel).to_contain_text(key)

    def visit(hash_: str) -> None:
        page.goto("about:blank")
        page.goto(viewer.url + hash_)

    visit("#/search?q=kettle")
    first()
    for tile in ("Calls", "Messages", "Unknown signals", "Encrypted"):
        visit("#/home?night=2025-10-25")
        page.get_by_role("region", name="Counts").get_by_role("link", name=tile).click()
        first()
    visit("#/recordings")
    table = page.get_by_role("table", name="Recordings", exact=True)
    [evening] = [recording for recording in data.recordings() if recording.name == "evening"]
    last = table.locator("tbody tr").last
    details = last.locator(f'a[href="#/recordings?recording={evening.source["uid"][:32]}"]')
    last.get_by_role("link").and_(details).click()
    page.get_by_role("link", name="See its items").click()
    first()


def _clips(page: Page, viewer: Viewer) -> None:
    """A viewer with a folder of clips: the state of each, and the pair of files from the panel."""
    browser = page.context.browser
    assert browser
    with TemporaryDirectory() as name:
        folder = Path(name)
        (folder / "sets").mkdir()
        world: Any = SimpleNamespace(pg=viewer.pg, folder=folder, clients=[])
        bench = Bench(cast("Any", world), folder / "sets")
        faint = {"duration_s": 0.5, "snr_db": 25.125, "symbol_rate": 123.625}
        bench.load(
            message(20),
            ("faint", "observations", "unknown", FAINT, 20, faint),
            ("secret", "calls", "dmr", SECRET, 40, HIDDEN),
            alone=True,
        )
        cut = Cut(19, 3)
        weak = ("observation", "unknown", FAINT, "under 9 dB over noise", 1)
        uid = digest("recording 1")
        bench.write([cut], skipped=(weak,), info={"recording_uid": uid})

        async def read() -> bool:
            db = Database(viewer.pg.info.dsn, viewer.pg.info.dsn)
            await db.open()
            try:
                return await media.catch_up(db, bench.root)
            finally:
                await db.close()

        with ThreadPoolExecutor(1) as other:  # Playwright has an event loop in this thread
            assert other.submit(lambda: asyncio.run(read())).result(90)
        viewer.pg.execute("SET search_path=radio,public")
        roots = "[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='sets'\n"
        reader = servers.as_reader(viewer.pg.info.dsn)
        with servers.viewer(folder, reader, roots) as url:
            _apart(browser, lambda fresh: _stored(fresh, url, bench, uid[:32]))


def _stored(page: Page, url: str, bench: Bench, recording: str) -> None:
    def show(hz: int, second: int) -> Locator:
        panel = _open(page, url, (bench.keys[f"{hz} {second}"], recording))
        _unfold(panel)
        return panel

    panel = _open(page, url, (bench.keys[f"{FAINT} 20"], recording))
    expect(_state(panel, "Strength").locator("dd")).to_have_text("25.1 dB")
    expect(_state(panel, "Symbol rate").locator("dd")).to_have_text("124 Bd")
    for value in ("25.125", "123.625", "structured"):
        assert value not in panel.inner_text()
    panel.locator("summary", has_text="Technical detail").click()
    for value in ("25.125", "123.625", "structured"):
        assert value in panel.inner_text()
    _unfold(panel)
    expect(_state(panel, "Raw samples")).to_contain_text("Not kept")
    expect(_state(panel, "Raw samples")).to_contain_text("It was too weak.")
    expect(panel.get_by_role("button", name="Measure and bookmark")).to_have_count(0)
    panel = show(SECRET, 40)
    expect(panel.locator("h2")).to_contain_text(panel.locator(".p-type").inner_text())
    expect(panel.locator("h2")).to_contain_text(f"{SECRET / 1e6} MHz")
    expect(_state(panel, "Raw samples")).to_contain_text("Left out by policy")
    expect(_state(panel, "Raw samples")).to_contain_text("encrypted")
    expect(panel.get_by_role("button", name="SigMF")).to_have_count(0)

    panel = show(CENTRE, 20)
    samples = _state(panel, "Raw samples")
    expect(samples).to_contain_text("Available")
    expect(panel.get_by_role("button", name="Measure and bookmark")).to_be_visible()
    expect(samples).to_contain_text("3.0 s, 12.0 kHz wide, 192,000 bytes")
    expect(_state(panel, "Stored spectrum")).to_contain_text("Available")
    # The preview has its own status inside the clip's controls.
    download_status = samples.get_by_role("status").and_(samples.locator(".clip > p"))
    files = {}
    for what in ("samples", "metadata"):
        with page.expect_download() as wait:
            samples.get_by_role("button", name=f"Download {what}").click()
        files[what] = wait.value.suggested_filename, wait.value.path().read_bytes()
        expect(download_status).to_contain_text("The download has started")
    (data, body), (meta, side) = files["samples"], files["metadata"]
    assert re.fullmatch(r"airsweeper-[0-9a-f]{32}\.sigmf-data", data), data
    assert meta == data.replace("sigmf-data", "sigmf-meta")
    assert len(body) == 192_000
    assert json.loads(side)["global"]["core:sha512"] == hashlib.sha512(body).hexdigest()

    # The file goes while the panel is open. The panel says so, and the page stays.
    [path] = bench.root.glob("*/*/*/clips/*.sigmf-data.zst")
    path.unlink()
    samples.get_by_role("button", name="Download samples").click()
    expect(download_status).to_contain_text("Not downloaded. The file is no longer")
    expect(samples.get_by_role("button", name="Download samples")).to_be_enabled()


def check(page: Page, viewer: Viewer) -> None:
    message = _message(viewer)
    direct = _direct(viewer)
    call = direct[1]
    viewer.pg.execute(
        "UPDATE event SET fields=fields || %s::jsonb WHERE event_key=%s",
        (json.dumps({"audio_peak_dbfs": -24.5, "privacy_evidence": "embedded LC"}), call[0]),
    )
    prepare(viewer)
    _addressed(page, viewer, direct)
    panel = _open(page, viewer.url, message)
    expect(panel.locator(".p-type")).to_have_text("POCSAG pager")
    expect(panel.locator("h2")).to_contain_text("Test 7:")
    # The pager that the message is for, which is not the radio that heard it.
    people = panel.locator("section", has_text="Radios and devices")
    expect(people.locator("dt")).to_have_text(["Pager"])
    expect(panel.get_by_text("Receiver", exact=True)).to_be_hidden()
    # Simple at first: the long parts are closed.
    expect(panel.get_by_text("Start sample")).to_be_hidden()
    fixed = panel.locator("table.corrected tbody tr")
    expect(fixed.locator("th, td")).to_have_text(
        ["Function", "3", "77", "Origin", "nothing stored", "It names a stored file."]
    )
    checks = panel.locator(".checks")
    for label, value in (
        ("Payload check", "Passed"),
        ("Corrected bits", "2"),
        ("Decoder certainty", "uncertain"),
    ):
        expect(checks.locator("dl > div", has_text=label)).to_contain_text(value)
    expect(checks.locator("summary", has_text="Other readings")).to_be_visible()

    panel.locator("summary", has_text="Source").click()
    version = panel.locator("dl > div", has_text="Decoder version")
    expect(version).to_contain_text("0123456789ab…")
    version.get_by_role("button", name="Show all").click()
    expect(version).to_contain_text("0123456789abcdef" * 4)
    _complete(page, panel, message)
    for private in ("/invented", ".iq", ".mp3"):
        assert private not in panel.inner_text(), "a stored place is on the page"

    # A nested value becomes a filter, and a second one is added to it.
    page.evaluate(
        "document.querySelectorAll('#panel details').forEach((one) => (one.open = false))"
    )
    panel.locator("summary", has_text="All other fields").click()
    panel.locator("summary", has_text="Header").click()
    panel.get_by_role("button", name="Find items with Length 12").click()
    expect(page.locator("#view h1")).to_have_text("Search")
    assert _query(page) == ("field.header.length:12", message[0])
    settled(page)
    assert shown(page) == [message[0]], "the filter does not find the item it came from"
    page.evaluate("document.querySelectorAll('#panel details').forEach((one) => (one.open = true))")
    panel.get_by_role("button", name="Find items with Last no").click()
    assert _query(page) == ("field.header.length:12 field.header.flags.last:false", message[0])

    _states(page)
    expect(_state(panel, "Raw bytes")).to_contain_text("Available")
    expect(_state(panel, "Audio")).to_contain_text("Never captured")
    expect(_state(panel, "Raw samples")).to_contain_text("Not available yet")
    _copying(page, viewer, message)

    failed = _open(page, viewer.url, _pick(viewer, "e.checked='failed'"))
    _unfold(failed)
    expect(_state(failed, "Raw bytes")).to_contain_text("Left out by policy")

    encrypted = _pick(viewer, "e.encrypted AND e.seconds IS NULL")
    panel = _open(page, viewer.url, encrypted)
    expect(panel.locator(".note-box")).to_contain_text("encrypted")
    expect(panel.locator("section").first).to_contain_text("EX-TG9")
    # The line of the conversation says so too, among other words.
    expect(panel.get_by_text("length unknown", exact=True)).to_be_visible()
    expect(panel.locator(".start")).to_be_visible()
    _complete(page, panel, encrypted)
    expect(panel.get_by_role("button", name="Play")).to_have_count(0)
    expect(panel.get_by_role("link", name="audio")).to_have_count(0)
    expect(_state(panel, "Audio")).to_contain_text("Left out by policy")

    _complete(page, _open(page, viewer.url, call), call)
    _legacy_call(page, viewer, call)
    for where in ("e.kind='call' AND NOT e.encrypted AND e.seconds>1", "e.kind='signal'",
                  "e.kind='frame' AND e.raw IS NOT NULL", "e.frame_type='reading'",
                  "EXISTS(SELECT FROM position o WHERE o.event_id=e.id)"):  # fmt: skip
        item = _pick(viewer, where)
        _complete(page, _open(page, viewer.url, item), item)

    _from_rows(page, viewer)
    _clips(page, viewer)

    # One key in two recordings: the owner chooses, and the address then says which.
    twice = _pick(viewer, "d.text='Heard twice 0' AND r.radio='EX-Receiver-1'")
    other_one = _pick(viewer, "d.text='Heard twice 1' AND r.radio='EX-Receiver-2'")
    viewer.pg.execute("DROP INDEX radio.event_uid")
    viewer.pg.execute(
        "UPDATE event SET event_key_bytes=decode(%s,'hex'),uid=%s WHERE event_key=%s",
        (twice[0], twice[0][:32], other_one[0]),
    )
    page.goto("about:blank")
    page.goto(f"{viewer.url}#/calls?item={twice[0]}")
    panel = page.locator("#panel")
    expect(panel).to_contain_text("more than one recording")
    panel.get_by_role("button", name="EX-Receiver-2").click()
    expect(panel.locator("h2")).to_have_text("Heard twice 1")
    assert page.url.endswith(f"rec={other_one[1]}")

    # The same link in a browser that has never been here.
    link = f"{viewer.url}#/calls?item={message[0]}&rec={message[1]}"
    # Let the stored data arrive before the real edits reply on the original page.
    page.add_init_script("""{
        const real = window.fetch;
        window.fetch = async (url, options) => {
            const reply = await real(url, options);
            if (new URL(url, location.href).pathname.includes('/edits/items/')) {
                await new Promise(done => { window.releaseEdits = done; });
            }
            return reply;
        };
    }""")
    original = _open(page, viewer.url, message)
    until(page, "!!window.releaseEdits")
    page.evaluate("window.releaseEdits()")
    # These sections fetch their own data. Stored spectrum only settles the media request.
    for title in ("Your edits", "Radios and devices", "Receptions"):
        expect(original.get_by_role("heading", name=title, exact=True)).to_be_visible()
    expect(original.locator("summary", has_text="Decode again")).to_be_visible()
    here = original.inner_text()
    content = original.text_content() or ""
    assert page.url == link
    browser = page.context.browser
    assert browser

    def same(fresh: Page) -> None:
        fresh.goto(link)
        expect(fresh.locator("#panel").get_by_text("Stored spectrum")).to_be_attached()
        expect(fresh.locator("#panel")).to_have_text(content)
        assert fresh.locator("#panel").inner_text() == here

    _apart(browser, same)


def keyboard(page: Page, viewer: Viewer) -> None:
    message = _message(viewer)
    prepare(viewer)
    panel = _open(page, viewer.url, message)
    for name in ("All other fields", "Header"):
        # The panel comes after the list, where each row has three places to stop.
        viewer.tab_to(page, panel.locator("summary", has_text=name), most=300)
        page.keyboard.press("Enter")
    viewer.tab_to(page, panel.get_by_role("button", name="Find items with Length 12"))
    page.keyboard.press("Enter")
    expect(page.locator("#view h1")).to_have_text("Search")
    assert _query(page)[0] == "field.header.length:12"
    viewer.tab_to(page, panel.locator("summary", has_text="Stored data"))
    page.keyboard.press("Enter")
    viewer.tab_to(page, panel.get_by_role("button", name="Copy bytes"))
    page.keyboard.press("Enter")
    expect(panel.get_by_role("status")).to_have_text("Copied.")

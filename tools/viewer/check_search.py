"""The search screen and the shared result list, against the real service and database."""

from __future__ import annotations

import asyncio
import os
import re
import socket
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page, expect

from airsweeper import listen_search, listen_store
from airsweeper.viewer import migrate, refresh
from airsweeper.viewer.db import Database
from tests.viewer import data
from tests.viewer.data import servers
from tools.viewer.run import Viewer

SEARCH = "/api/v1/search"
ORDINARY = "e.kind<>'frame'"
IN_LONDON = "Europe/London"
NOWHERE = "#/nowhere"  # no screen has this address, so it stays quiet whatever is built
# Everything that the list ever showed, with the state of the count at that moment.
WATCH = """window.seen = [];
new MutationObserver(() => {
  const keys = [...document.querySelectorAll('#view .rows [data-key]')].map((row) => row.dataset.key);
  const state = document.querySelector('#view .count')?.dataset.state;
  const last = window.seen.at(-1);
  if (last?.state !== state || last?.keys.join() !== keys.join()) window.seen.push({ keys, state });
}).observe(document, { subtree: true, childList: true, attributes: true })"""

# A check can hold the next request of a kind, or lose or expire it: window.hold[name] is a promise of "go", "fail" or "expired". What is not lost goes to the
# real service, and an expired one carries a place that the service itself refuses.
HOLD = """const real = window.fetch;
window.hold = {};
window.open_ = { count: 0, routine: 0, page: 0, identities: 0, choices: 0, arrivals: 0, panel: 0 }; // requests without an answer, the held ones too
window.going = 0; // those that are not held
window.fetch = async (url, options = {}) => {
  const to = new URL(url, location.href);
  const name = to.pathname.endsWith('/count') ? (to.searchParams.has('routine') ? 'routine' : 'count')
    : { search: 'page', conversations: 'page', conversation: 'panel', identities: 'identities', arrivals: 'arrivals', counts: 'choices', choices: 'choices' }[to.pathname.split('/').at(-1)];
  if (!name) return real(url, options);
  const { signal } = options;
  const stopped = new Promise((_, stop) => signal?.addEventListener('abort', () => stop(signal.reason), { once: true }));
  stopped.catch(() => {});
  window.open_[name]++;
  let how = 'go';
  try {
    if (window.hold[name]) {
      how = await Promise.race([window.hold[name], stopped]);
      delete window.hold[name];
    }
    window.going++;
    try {
      if (how === 'fail') throw new TypeError('the network is gone');
      if (how === 'expired') to.searchParams.set(name === 'page' ? 'after' : 'marker', 'abc');
      const reply = await real(to, options);
      const body = await reply.json(); // it can come long after the headers, and until then the page has no answer
      reply.json = async () => body;
      return reply;
    } finally {
      window.going--;
    }
  } finally {
    window.open_[name]--;
  }
}"""
WAIT = """{
  const held = new Promise((go) => { window.letGo = () => go('go'); });
  window.hold = { count: held, routine: held };
}"""
HOLD_THESE = """(names) => {
  const held = new Promise((go) => { window.letGo = go; });
  window.hold = Object.fromEntries(names.map((name) => [name, held]));
}"""
# All that a reader can see or has set on the screen.
STATE = """() => {
  const view = document.querySelector('#view');
  const all = (query, read) => [...view.querySelectorAll(query)].map(read);
  return {
    address: location.hash,
    text: view.innerText,
    boxes: all('input', (one) => [one.id || one.value, one.type === 'checkbox' ? one.checked : one.value]),
    pressed: all('[aria-pressed=true]', (one) => one.textContent),
    wrong: all('[aria-invalid]', (one) => one.id),
    busy: all('[aria-busy]', (one) => one.className),
    keys: all('.rows [data-key]', (one) => one.dataset.key),
  };
}"""
# Until no request is open but the held ones.
QUIET = """async () => {
  for (let still = 0, i = 0; still < 8; i++) {
    if (i > 2000) throw new Error('never quiet');
    await new Promise((done) => setTimeout(done, 5));
    still = window.going ? 0 : still + 1;
  }
}"""
# Every order and outcome of the two counts, with everything that a reader can do between them.
COUNTS = """async (wanted) => {
  const at = (path) => import(new URL(path, location.origin).href);
  const [{ resultList }, { parse }] = await Promise.all(['/core/results.js', '/core/address.js'].map(at));
  const place = document.querySelector('#view > div');
  const problems = [];
  let list, view, said;
  const open = (fixed = {}) => {
    view?.abort();
    view = new AbortController();
    list = resultList({ address: parse('#/messages'), signal: view.signal, go() {} }, { fixed });
    place.replaceChildren(list.node);
  };
  const press = (...names) => {
    const found = [...list.node.querySelectorAll('button')].filter((one) => names.includes(one.textContent.trim()));
    for (const one of found) if (one.isConnected) one.click();
    return found.length;
  };
  const state = (name) => list.node.querySelector(name === 'count' ? '.count' : '.hidden-count').dataset.state;
  // Quiet: every request that is still open is one that this check holds.
  const quiet = async () => {
    for (let still = 0, i = 0; still < 3; i++) {
      if (i > 2000) throw new Error(`never quiet: ${said}`);
      await new Promise((done) => setTimeout(done, 5));
      still = window.going ? 0 : still + 1;
    }
  };
  const check = (when) => {
    for (const name of ['count', 'routine']) {
      if (['pending', 'working'].includes(state(name)) && !window.open_[name] && !window.open_.page) {
        problems.push(`${said}: ${name} is ${state(name)} ${when}, and nothing was asked`);
      }
    }
  };
  const more = async (how) => {
    window.hold.page = Promise.resolve(how);
    press('Show more');
    await quiet();
    delete window.hold.page;
  };
  const leave = async () => {
    list.pause();
    await quiet();
    list.resume();
  };
  const between = {
    nothing() {},
    'count again': () => press('Count again'),
    'count again twice': async () => { press('Count again'); await quiet(); press('Count again'); },
    'load more': () => more('go'),
    'load more, which fails': () => more('fail'),
    'load more, which has expired': () => more('expired'),
    'leave and come back': leave,
    'load more, which fails, then leave and come back': async () => { await more('fail'); await leave(); },
    'load again': () => list.reload(),
    'new search': () => open({ kind: 'message' }),
  };
  let ran = 0;
  for (const order of [['count', 'routine'], ['routine', 'count']]) {
    for (const one of ['go', 'fail', 'expired']) for (const two of ['go', 'fail', 'expired']) {
      for (const [name, act] of Object.entries(between)) {
        said = `${order[0]} ${one}, ${name}, ${order[1]} ${two}`;
        const answer = {};
        window.hold = Object.fromEntries(order.map((which) => [which, new Promise((go) => { answer[which] = go; })]));
        open();
        await quiet();
        check('after the rows');
        answer[order[0]](one);
        await quiet();
        check('after the first answer');
        await act();
        await quiet();
        check('after the action');
        answer[order[1]](two);
        await quiet();
        check('after both answers');
        // Whatever happened, the page offers a way on, and that ends with both numbers.
        window.hold = {};
        for (let i = 0; i < 5 && press('Load the list again', 'Try again', 'Count again'); i++) await quiet();
        check('at the end');
        const text = (part) => list.node.querySelector(part).textContent;
        const { count, routine } = name === 'new search' ? wanted.messages : wanted.all;
        if (text('.count') !== `${count} items`) problems.push(`${said}: the count ends as ${text('.count')}`);
        if (!text('.hidden-count').startsWith(routine)) problems.push(`${said}: the frames end as ${text('.hidden-count')}`);
        ran++;
      }
    }
  }
  view.abort();
  return { ran, problems };
}"""
# Two filters, the second at a moment just after the address changed for the first.
TWO_CHANGES = """async ([first, second, moment]) => {
  const set = ([id, value]) => {
    const one = document.getElementById(id);
    if (one.type === 'checkbox') return one.click();
    one.value = value;
    one.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const later = { 'at once': queueMicrotask, 'a task later': (act) => setTimeout(act), '1 ms later': (act) => setTimeout(act, 1) }[moment];
  const real = history.replaceState;
  await new Promise((done) => {
    history.replaceState = function (...entry) {
      history.replaceState = real;
      real.apply(history, entry);
      later(() => { set(second); done(); });
    };
    set(first);
  });
}"""
# The five actions belong to other issues. Stand-ins show what the list tells every action.
ACTIONS = """async () => {
  const { setActions } = await import(new URL('/core/actions.js', location.origin).href);
  const words = { tag: 'Tag', export: 'Export', map: 'Map', queue: 'Queue', rule: 'Make a rule for' };
  window.given = [];
  setActions(Object.entries(words).map(([name, word]) => [name, {
    label: ({ count }) => `${word} ${count ?? "all matching"} items`, run: (target) => window.given.push(target) }]));
}"""


def prepare(viewer: Viewer) -> None:
    """Make the viewer's own tables and fill them once, as the worker does."""
    if viewer.prepared:
        return  # The runner already filled this read-only snapshot.
    with viewer.pg.transaction():
        for group in migrate.SCHEMAS:
            migrate.apply(viewer.pg, group)
        migrate._let_read(viewer.pg, servers.READER)
    catch_up(viewer)
    viewer.pg.execute("SET search_path=radio,public")


def catch_up(viewer: Viewer) -> None:
    async def work() -> bool:
        db = Database(viewer.pg.info.dsn, viewer.pg.info.dsn)
        await db.open()
        try:
            return await refresh.refresh(db, 60)
        finally:
            await db.close()

    with ThreadPoolExecutor(1) as other:  # Playwright has an event loop in this thread
        end = time.monotonic() + 90
        # False also means that the worker of this viewer, if it has one, was at it just now.
        while not other.submit(lambda: asyncio.run(work())).result(90):
            assert time.monotonic() < end, "the search copy was never read to the end"
            time.sleep(0.2)


def arrive(viewer: Viewer, name: str, *texts: str) -> None:
    """Load one more recording. Its items are newer than all others."""
    made = data.Recording(name, "EX-Receiver-3", datetime(2025, 10, 26, 6, tzinfo=UTC), data.PAGER)
    for i, text in enumerate(texts):
        made.heard("example", 10 + i, decoded={"text": text})
    with TemporaryDirectory() as folder:
        path = Path(folder) / f"{name}.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
        listen_search.sync(viewer.pg, path)
    viewer.pg.execute("SET search_path=radio,public")


def stored(viewer: Viewer, where: str, *values: Any) -> list[str]:
    """The keys that must be shown, newest first, read without the viewer's code."""
    rows = viewer.pg.execute(
        f"""SELECT e.event_key FROM event e JOIN recording r ON r.id=e.recording_id
        LEFT JOIN protocol p ON p.id=e.protocol_id LEFT JOIN document d ON d.event_id=e.id AND d.part='message'
        WHERE {where} ORDER BY e.t DESC,e.uid DESC,r.uid DESC""".encode(),
        values,
    )
    return [key for (key,) in rows]


def of(value: str, *schemes: str) -> str:
    """SQL for the items that name an identity."""
    only = f"AND q.scheme IN ({','.join(repr(one) for one in schemes)})" if schemes else ""
    return f"""EXISTS(SELECT FROM event_party x JOIN party q ON q.id=x.party_id
        WHERE x.event_id=e.id AND q.value='{value}' {only})"""


def shown(page: Page) -> list[str]:
    return page.locator("#view .rows [data-key]").evaluate_all(
        "rows => rows.map(r => r.dataset.key)"
    )


def rows(page: Page) -> Locator:
    return page.locator("#view .rows [data-open]")


def count(page: Page) -> Locator:
    return page.locator("#view .count")


def box(page: Page) -> Locator:
    return page.get_by_role("combobox", name="Search", exact=True)


def settled(page: Page, state: str = "exact", timeout: float = 15_000) -> None:
    expect(count(page)).to_have_attribute("data-state", state, timeout=timeout)


def visit(page: Page, viewer: Viewer, hash_: str = "#/search") -> None:
    """Open an address as a new page, with nothing kept from the one before."""
    page.goto("about:blank")
    page.goto(viewer.url + hash_)


def nowhere(page: Page) -> Locator:
    return page.get_by_role("heading", name="Not found", level=1)


def land(page: Page, viewer: Viewer) -> None:
    """Open the viewer on a page that sends no requests."""
    visit(page, viewer, NOWHERE)
    nowhere(page).wait_for()


def search(page: Page, text: str) -> None:
    box(page).fill(text)
    box(page).press("Enter")


def everything(page: Page) -> list[str]:
    """Press Show more to the end."""
    settled(page)
    more = page.get_by_role("button", name="Show more")
    done = page.get_by_text(re.compile("^That is everything"))
    while more.or_(done).first.text_content() == "Show more":
        before = rows(page).count()
        more.click()
        expect(rows(page).nth(before)).to_be_attached()
    return shown(page)


@contextmanager
def held(viewer: Viewer) -> Generator[None]:
    """Let every read of the items wait, as behind a very slow query."""
    with servers.connect(viewer.pg.info.dsn) as other, other.transaction():
        other.execute("LOCK TABLE radio.event IN ACCESS EXCLUSIVE MODE")
        yield


@contextmanager
def slow(viewer: Viewer, seconds: float) -> Generator[None]:
    """Let the viewer take this long for each item that it looks at, as with far more items."""
    viewer.pg.execute(
        f"""CREATE FUNCTION public.slowly() RETURNS boolean LANGUAGE plpgsql AS
            $$ BEGIN PERFORM pg_sleep({seconds}); RETURN true; END $$;
        CREATE POLICY slowly ON radio.event TO {servers.READER} USING (public.slowly());
        ALTER TABLE radio.event ENABLE ROW LEVEL SECURITY""".encode()
    )
    try:
        yield
    finally:
        viewer.pg.execute(
            """ALTER TABLE radio.event DISABLE ROW LEVEL SECURITY;
            DROP POLICY slowly ON radio.event; DROP FUNCTION public.slowly()"""
        )


def reading(viewer: Viewer) -> int:
    row = viewer.pg.execute(
        "SELECT count(*) FROM pg_stat_activity WHERE usename=%s AND state='active'",
        (servers.READER,),
    ).fetchone()
    assert row
    return row[0]


def wait_for(page: Page, true: Callable[[], bool], what: str) -> None:
    for _ in range(100):
        if true():
            return
        page.wait_for_timeout(50)
    raise AssertionError(what)


def rows_before_counts(page: Page, viewer: Viewer) -> None:
    visit(page, viewer)
    settled(page)
    wanted = stored(viewer, ORDINARY)
    expect(count(page)).to_have_text(f"{len(wanted):,} items")
    first = next(one for one in page.evaluate("window.seen") if one["keys"])
    assert (len(first["keys"]), first["state"]) == (50, "pending"), "the count was there first"
    assert everything(page) == wanted
    # The end of the list, a frame and a call that a filter leaves out are all accounted for.
    expect(page.locator(".hidden-count")).to_contain_text(
        f"{len(stored(viewer, 'NOT ' + ORDINARY)):,} routine frames hidden"
    )


def copied_frequency(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/search?type=pocsag")
    settled(page)
    freq = page.locator("#view .freq").first
    text = freq.text_content()
    freq.evaluate("node => getSelection().selectAllChildren(node)")
    page.keyboard.press("Control+C")
    visit(page, viewer)
    settled(page)
    box(page).focus()
    page.keyboard.press("Control+V")
    expect(box(page)).to_have_value(str(text))
    box(page).press("Enter")
    hertz = round(float(str(text).split()[0]) * 1e6)
    chip = page.get_by_role("button", name=re.compile("^Frequency"))
    expect(chip).to_have_text(f"Frequency {text}, exactly")
    exact = everything(page)
    assert exact == stored(viewer, f"{ORDINARY} AND e.freq_hz=%s", hertz)
    chip.click()
    dialog = page.get_by_role("dialog", name="Change the frequency")
    dialog.get_by_label("Tolerance").fill("12.5")
    dialog.get_by_label("Tolerance").press("Enter")
    expect(chip).to_have_text(f"Frequency {text}, 12.5 kHz on both sides")
    near = everything(page)
    assert near == stored(viewer, f"{ORDINARY} AND abs(e.freq_hz-%s)<=12500", hertz)
    assert len(near) > len(exact), "the tolerance changed nothing"
    page.go_back()
    expect(chip).to_have_text(f"Frequency {text}, exactly")
    assert shown(page) == exact, "Back did not bring the list as it was"


def same_items_elsewhere(page: Page, viewer: Viewer) -> None:
    """The real Messages screen hands exactly its filtered items over to Search."""
    visit(page, viewer, "#/messages?type=pocsag&kind=message")
    settled(page)
    expect(count(page)).to_have_text(f"{data.EXPECTED['pager messages']} items")
    filters = page.get_by_role("form", name="Filter messages")
    filters.get_by_role("combobox", name="Check").select_option("failed")
    filters.get_by_role("button", name="Apply filters").click()
    expect(count(page)).to_have_text(f"{data.EXPECTED['pager messages that failed']} items")
    settled(page)
    expect(page.get_by_text("That is everything.", exact=True)).to_be_visible()
    table = page.get_by_role("table", name="Messages", exact=True)
    before = table.locator("tbody tr[data-key]").evaluate_all(
        "rows => rows.map(r => r.dataset.key)"
    )
    failed = "p.name='pocsag' AND e.kind='message' AND e.checked='failed'"
    assert len(before) == data.EXPECTED["pager messages that failed"]
    assert before == stored(viewer, failed)
    page.get_by_role("link", name="Open in Search").click()
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    assert everything(page) == before, "the link to Search lost a filter"
    assert "message_group=messages" in page.url
    for name in ("Messages", "Check failed"):
        expect(page.get_by_role("checkbox", name=name, exact=True)).to_be_checked()


def one_radio(page: Page, viewer: Viewer) -> None:
    ordinary, routine = (
        data.EXPECTED["EX-101 ordinary items"],
        data.EXPECTED["EX-101 routine items"],
    )
    hidden = page.locator(".hidden-count")
    visit(page, viewer)
    settled(page)
    search(page, "EX-101")
    # The word means the number on both systems, and the page says so.
    who = page.locator(".who")
    expect(who).to_have_count(2)
    expect(who.filter(has_text="DMR radio")).to_contain_text("26 routine frames")
    settled(page)
    assert everything(page) == stored(viewer, f"{ORDINARY} AND {of('EX-101')}")
    assert len(shown(page)) == ordinary + 1
    page.get_by_role("button", name="Only EX-101 on DMR radio").click()
    expect(count(page)).to_have_text(f"{ordinary} items")
    expect(hidden).to_contain_text(f"{routine} routine frames hidden")
    one = of("EX-101", "dmr-radio")
    assert everything(page) == stored(viewer, f"{ORDINARY} AND {one}")
    hidden.get_by_role("button", name="Show them").click()
    expect(count(page)).to_have_text(f"{ordinary + routine} items")
    assert everything(page) == stored(viewer, one)
    expect(hidden).to_be_empty()
    # Typed as one identity, it is the same without a click.
    page.get_by_role("button", name="Clear all").click()
    expect(page.locator(".active")).to_be_hidden()
    search(page, "dmr-radio::EX-101")
    expect(count(page)).to_have_text(f"{ordinary} items")
    expect(hidden).to_contain_text(f"{routine} routine frames hidden")


def times(page: Page, viewer: Viewer) -> None:
    now = datetime(2025, 10, 26, 10, tzinfo=UTC)
    page.clock.set_fixed_time(now)
    visit(page, viewer)
    settled(page)
    since = lambda **ago: (now - timedelta(**ago), datetime(2100, 1, 1, tzinfo=UTC))
    midnight = datetime(2025, 10, 25, 23, tzinfo=UTC)  # in London, where it was still summer
    for name, (start, end) in {
        "Yesterday evening": (midnight - timedelta(hours=6), midnight),
        "Last 24 hours": since(hours=24),
        "Last 7 days": since(days=7),
    }.items():
        page.get_by_role("button", name=name).click()
        expect(page.locator(".active")).to_contain_text("From")
        inside = stored(viewer, f"{ORDINARY} AND e.t>=%s AND e.t<%s", start, end)
        expect(count(page)).to_have_text(f"{len(inside):,} items")
        assert inside
        assert everything(page) == inside, name
        page.get_by_role("button", name="Clear all").click()
        expect(page.locator(".active")).to_be_hidden()
        settled(page)
    page.get_by_role("button", name="Choose a time range").click()
    dialog = page.get_by_role("dialog", name="Choose a time range")
    dialog.get_by_label("From").fill("2025-10-26T01:30")
    dialog.get_by_label("Before").fill("2025-10-26T01:30")
    dialog.get_by_label("Before").press("Enter")
    # The clock showed 01:30 twice that night, so this is one hour and not nothing.
    twice = datetime(2025, 10, 26, 0, 30, tzinfo=UTC)
    inside = stored(viewer, f"{ORDINARY} AND e.t>=%s AND e.t<%s", twice, twice + timedelta(hours=1))
    expect(dialog).to_be_hidden()
    expect(count(page)).to_have_text(f"{len(inside)} items")
    assert everything(page) == inside
    # An address can name another zone. 23:00 at +05:00 is 19:00 in London, so before 19:30.
    visit(page, viewer, f"#/search?from={quote('2025-10-25T23:00:00+05:00')}")
    settled(page)
    page.get_by_role("button", name="Choose a time range").click()
    dialog.get_by_label("Before").fill("2025-10-25T19:30")
    dialog.get_by_label("Before").press("Enter")
    expect(dialog).to_be_hidden()
    # No receiver was on for one hour, which is not the same as nothing found.
    empty = data.EMPTY_HOUR + timedelta(minutes=10)
    span = (
        f"from={quote(empty.isoformat())}&to={quote((empty + timedelta(minutes=20)).isoformat())}"
    )
    visit(page, viewer, f"#/search?{span}")
    expect(page.get_by_role("heading", name="Nothing was recorded then")).to_be_visible()
    visit(page, viewer, "#/search?q=nosuchwordhere")
    expect(page.get_by_role("heading", name="Nothing matched")).to_be_visible()


def recorded_night(page: Page, viewer: Viewer) -> None:
    """Eleven daytime recordings must not hide an older evening."""
    from tools.viewer.check_player import until

    page.clock.set_fixed_time(datetime(2025, 11, 14, 12, tzinfo=UTC))
    viewer.pg.execute(
        """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        SELECT lpad(n::text,32,'0')::uuid,'/invented/day'||n,'EX-Receiver-1',
            '2025-11-01T12:00Z'::timestamptz+n*interval '1 day'
            + CASE WHEN n=0 THEN interval '8 hours' ELSE interval '0' END,
            600,150000000,2400000 FROM generate_series(0,11) n"""
    )
    visit(page, viewer)
    preset = page.get_by_role("button", name="Last recorded night", exact=True)
    preset.press("Enter")
    until(
        page,
        "location.hash.includes('from=') || document.body.innerText.includes('No recorded night')",
    )
    params = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert "from" in params, "Daytime recordings hid the last recorded night"
    assert datetime.fromisoformat(params["from"][0]) == datetime(2025, 11, 1, 18, tzinfo=UTC)
    assert datetime.fromisoformat(params["to"][0]) == datetime(2025, 11, 2, 8, tzinfo=UTC)

    # Refresh the search copy after adding the synthetic recordings, before checking counts.
    catch_up(viewer)
    # Before the first recording, keep the current query and allow another attempt.
    page.clock.set_fixed_time(datetime(2025, 10, 1, 12, tzinfo=UTC))
    visit(page, viewer, "#/search?q=kettle")
    settled(page)
    original = page.url
    preset.press("Space")
    expect(page.get_by_text("No recorded night was found.")).to_be_visible()
    expect(preset).to_be_enabled()
    assert page.url == original


def ordering(page: Page, viewer: Viewer) -> None:
    visit(page, viewer)
    settled(page)
    newest = stored(viewer, ORDINARY)
    order = page.get_by_role("combobox", name="Sort by")
    order.select_option("oldest")
    expect(rows(page).first.locator("..")).to_have_attribute("data-key", newest[-1])
    settled(page)
    page.get_by_role("button", name="Show more").click()
    expect(rows(page)).to_have_count(100)
    assert shown(page) == newest[::-1][:100]
    height = rows(page).first.bounding_box()["height"]
    compact = page.get_by_role("checkbox", name="Compact rows")
    compact.check()
    assert rows(page).first.bounding_box()["height"] < height
    rows(page).first.focus()
    page.keyboard.press("x")
    checkboxes = page.locator("#view .pick input")
    expect(checkboxes.first).to_be_checked()
    checkboxes.nth(3).click(modifiers=["Shift"])
    assert (
        page.locator("#view .pick input:checked").evaluate_all(
            "boxes => boxes.map(b => b.closest('[data-key]').dataset.key)"
        )
        == newest[::-1][:4]
    )
    expect(page.get_by_role("button", name="Add selected to collection")).to_be_visible()
    if folder := os.getenv("DISCOVER_SHOTS"):
        page.screenshot(path=Path(folder) / f"compact-{viewer.theme}.png")
    page.reload()
    expect(order).to_have_value("oldest")
    expect(compact).to_be_checked()
    compact.uncheck()
    # An edit notification from a different tab must reload the current order too.
    other = page.context.new_page()
    try:
        visit(other, viewer)
        settled(other)
        with page.expect_request(lambda req: urlsplit(req.url).path == SEARCH) as reload:
            other.evaluate("import('./core/editing.js').then(m => m.edited())")
        assert parse_qs(urlsplit(reload.value.url).query)["sort"] == ["oldest"]
    finally:
        other.close()


def discover(page: Page, viewer: Viewer) -> None:
    viewer.pg.execute("""
        INSERT INTO viewer.edit(kind,subject,source,value) VALUES
          ('name','dmr-radio::EX-101','owner','"Example depot"'),
          ('saved_search',gen_random_uuid()::text,'hand',
           '{"name":"Example pages","filters":{"q":["kettle"]},"sort":null}')
    """)
    visit(page, viewer)
    settled(page)
    page.get_by_role("button", name="Saved views").click()
    drawer = page.get_by_role("dialog", name="Saved views")
    saved = drawer.get_by_role("link", name="Example pages")
    expect(saved).to_be_visible()
    if folder := os.getenv("DISCOVER_SHOTS"):
        page.screenshot(path=Path(folder) / f"drawer-{viewer.theme}.png")
    saved.click()
    expect(box(page)).to_have_value("kettle")
    settled(page)
    page.keyboard.press("Control+k")
    command = page.get_by_role("searchbox", name="Find a command")
    command.fill("Example")
    dialog = page.get_by_role("dialog", name="Command palette")
    expect(dialog.get_by_role("link", name="View: Example pages")).to_have_attribute(
        "href", "#/search?q=kettle"
    )
    identity = dialog.get_by_role("link", name="Identity: Example depot (EX-101)")
    expect(identity).to_be_visible()
    if folder:
        page.screenshot(path=Path(folder) / f"palette-{viewer.theme}.png")
    identity.click()
    expect(page.locator("#who")).to_have_text("EX-101")
    page.keyboard.press("Control+k")
    command.fill("Example pages")
    dialog.get_by_role("link", name="View: Example pages").click()
    expect(box(page)).to_have_value("kettle")


def query_aids(page: Page, viewer: Viewer) -> None:
    """Suggestions come from the viewer and shortcuts go through the ordinary results list."""
    from tools.viewer.check_player import until  # check_player uses this module's fixtures

    viewer.pg.execute("INSERT INTO viewer.tag(name) VALUES ('sample marker'), ('other marker')")
    now = datetime(2025, 10, 29, 10, tzinfo=UTC)  # days after the last recorded night
    page.clock.set_fixed_time(now)
    visit(page, viewer)
    settled(page)

    def option(name: str) -> Locator:
        return page.get_by_role("option", name=name, exact=True)

    box(page).focus()
    page.keyboard.type("kettle sn")
    expect(option("snr>=")).to_be_visible()
    expect(box(page)).to_be_focused()
    box(page).fill("kettle snr>")
    expect(option("snr>=")).to_be_visible()
    box(page).fill("kettle field.opc")
    expect(option("field.opcode=")).to_be_visible()
    box(page).fill('text:"kettle sn')
    expect(page.get_by_role("listbox", name="Query suggestions")).to_be_hidden()
    box(page).fill("kettle tag:sa")
    completed = 'kettle tag:"sample marker"'
    expect(option('tag:"sample marker"')).to_be_visible()
    expect(option('tag:"other marker"')).to_have_count(0)
    box(page).fill(completed + ' tag:"other m')
    expect(option('tag:"other marker"')).to_be_visible()
    box(page).fill("kettle tag:sa")
    option('tag:"sample marker"').click()
    expect(box(page)).to_have_value(completed)
    box(page).press("Enter")
    expect(page.get_by_role("button", name="Remove the filter Tag: sample marker")).to_be_visible()
    expect(page.get_by_role("heading", name="Nothing matched")).to_be_visible()

    with page.expect_request(
        lambda request: (
            urlsplit(request.url).path in {f"{SEARCH}/choices", "/api/v1/summary/counts"}
        )
    ) as asked:
        visit(page, viewer)
        settled(page)
    assert urlsplit(asked.value.url).path == f"{SEARCH}/choices", (
        "Search requested the epoch-wide summary for filter choices"
    )
    until(page, "document.querySelector('#f-receiver-EX-Receiver-1') !== null")
    # The listen sync copy still offers filters, without inventing counts it does not precompute.
    messages_box = page.get_by_role("checkbox", name="Messages", exact=True)
    expect(messages_box).to_have_accessible_description("")
    expect(messages_box.locator("..")).to_have_text("Messages")

    for label, start, end in (
        ("Last hour", now - timedelta(hours=1), now),
        ("Today", datetime(2025, 10, 29, tzinfo=UTC), datetime(2025, 10, 30, tzinfo=UTC)),
        (
            "Last recorded night",
            datetime(2025, 10, 25, 17, tzinfo=UTC),
            datetime(2025, 10, 26, 8, tzinfo=UTC),
        ),
    ):
        visit(page, viewer, "#/search?from=2025-10-25T17:00Z&to=2025-10-26T04:00Z")
        page.get_by_role("button", name=label, exact=True).click()
        expect(page).to_have_url(re.compile(f"to={end:%Y-%m-%dT%H}"))
        params = parse_qs(page.url.split("?", 1)[1])
        assert datetime.fromisoformat(params["from"][0]) == start
        assert datetime.fromisoformat(params["to"][0]) == end

    band = page.get_by_role("button", name="70 cm", exact=True)
    band.press("Space")
    expect(band).to_have_attribute("aria-pressed", "true")
    inside = stored(viewer, f"{ORDINARY} AND e.freq_hz>=430000000 AND e.freq_hz<440000000")
    assert inside and everything(page) == inside


def replaced_search(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/search?q=EX-U9")
    settled(page, "exact")
    old = stored(viewer, "d.text ILIKE '%%kettle%%'")
    new = stored(viewer, "d.text ILIKE '%%parasol%%' OR d.text ILIKE '%%lamp%%'")
    assert old
    assert new
    page.evaluate("window.seen = []")
    with held(viewer):
        search(page, "kettle")
        wait_for(page, lambda: reading(viewer) > 0, "the first search did not start")
        search(page, "")  # an empty box is a search too: for everything
        search(page, "lamp")
        wait_for(page, lambda: reading(viewer) <= 1, "the old query still runs on the server")
        assert not page.evaluate(
            "window.seen.some((one) => one.state === 'exact' && one.keys.length)"
        )
    expect(page).to_have_url(re.compile("q=lamp"))
    assert everything(page) == new
    ever = {key for one in page.evaluate("window.seen") for key in one["keys"]}
    assert not ever & (set(old) - set(new)), "rows of the old search were shown"


def links_from_other_screens(page: Page, viewer: Viewer) -> None:
    """Every link from Home and Recordings opens the items that it speaks of."""
    inside = "e.t>='2025-10-25T17:00Z' AND e.t<'2025-10-26T08:00Z'"
    home = "#/home?night=2025-10-25"

    def follow(link: Locator, where: str) -> list[str]:
        link.click()
        expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
        wanted = stored(viewer, where)
        assert wanted
        assert everything(page) == wanted, page.url
        return wanted

    tiles = {
        "Calls": f"e.kind='call' AND {inside}",
        "Messages": f"e.kind='message' AND {inside}",
        "Unknown signals": f"e.kind='signal' AND {inside}",
        "Encrypted": f"e.encrypted AND {inside}",  # its routine frames too
    }
    # The store refuses such a frame today. If one ever comes, the tile and the search must agree.
    frames = "SELECT id FROM event e WHERE kind='frame' AND " + inside + " ORDER BY id LIMIT 3"
    viewer.pg.execute(
        f"UPDATE viewer_derived.search_item SET encrypted=true WHERE event IN ({frames})"
    )
    viewer.pg.execute(f"UPDATE event SET encrypted=true WHERE id IN ({frames})")
    assert len(stored(viewer, f"{tiles['Encrypted']} AND e.kind='frame'")) == 3
    for name, where in tiles.items():
        visit(page, viewer, home)
        tile = page.get_by_role("region", name="Counts").get_by_role("link", name=name)
        number = tile.locator("b").inner_text()
        assert number == f"{len(follow(tile, where)):,}", f"{name} has another number on Home"

    visit(page, viewer, home)
    hours = page.locator("#view a[href*='from=2025-10-25T22']").first
    hour = "e.t>='2025-10-25T22:00Z' AND e.t<'2025-10-25T23:00Z'"
    follow(hours, f"{ORDINARY} AND {hour}")

    visit(page, viewer, home)
    new = page.locator("section.card").filter(
        has=page.get_by_role("heading", name="Heard for the first time", exact=True)
    )
    identities = new.get_by_role("listitem").get_by_role("link")
    expect(identities).to_have_count(5)
    expect(new.get_by_role("link", name="View all first heard", exact=True)).to_be_visible()
    view = page.locator("#view")
    frames_link = view.get_by_role("link", name="control frames")
    expect(frames_link).to_be_visible()
    expect(view.locator('[aria-busy="true"]')).to_have_count(0)
    # The hour chart and the coverage summary must tell the same story about this night.
    visits = page.evaluate(
        """performance.getEntriesByType('resource').filter(
          one => new URL(one.name).pathname.endsWith('/recordings/timeline')).length"""
    )
    dates = {"from": ["2025-10-25T17:00:00.000Z"], "to": ["2025-10-26T08:00:00.000Z"]}
    targets = {}
    for screen in ("calls", "trunked", "identity"):
        urls = view.locator(f'a[href^="#/{screen}?"]').evaluate_all("a => a.map(x => x.hash)")
        targets[screen] = [
            q for url in urls if (q := parse_qs(url.split("?")[1])).items() >= dates.items()
        ]
    calls = view.get_by_role("region", name="Counts").get_by_role("link", name="Calls")
    raw = calls.filter(has_text="records").count()
    frames_url = frames_link.get_attribute("href")
    assert visits == raw == 1 and all(targets.values()), (visits, targets, raw, frames_url)
    follow(frames_link, f"e.kind='frame' AND {inside}")

    only_frames = 0
    for i in range(5):
        visit(page, viewer, home)
        link = identities.nth(i)
        url = link.get_attribute("href")
        assert url and url.startswith("#/identity?")
        params = parse_qs(url.split("?")[1])
        assert params.items() >= dates.items() and params["routine"] == ["yes"]
        scheme, _, value = unquote(params["id"][0]).split(":")
        where = f"{of(value, scheme)} AND {inside}"
        wanted = stored(viewer, where)
        assert wanted
        if not stored(viewer, f"{ORDINARY} AND {where}"):
            only_frames += 1
        link.click()
        assert everything(page) == wanted, page.url
    assert only_frames

    [(uid,)] = viewer.pg.execute(
        "SELECT replace(uid::text,'-','') FROM recording WHERE path LIKE '%/trunk.iq'"
    )
    visit(page, viewer, f"#/recordings?recording={uid}")
    follow(page.get_by_role("link", name="See its items"), f"{ORDINARY} AND r.uid='{uid}'")


def names_of_types(page: Page, viewer: Viewer) -> None:
    """Types have their plain names in the list, the rows and the chips, never the decoder's own."""
    visit(page, viewer)
    settled(page)
    types = page.get_by_role("group", name="Type", exact=True)
    expect(types.get_by_role("checkbox", name="POCSAG pager", exact=True)).to_be_visible()
    expect(types).not_to_contain_text("pocsag")
    expect(types).not_to_contain_text("nknown")  # that is a kind already
    everything(page)
    expect(page.locator("#view .rows")).not_to_contain_text("pocsag")
    expect(page.locator("#view .rows")).not_to_contain_text("GMT+0")
    expect(page.locator("#view .rows")).to_contain_text(" GMT")
    types.get_by_role("checkbox", name="POCSAG pager", exact=True).check()
    expect(page).to_have_url(re.compile("type=pocsag"))
    expect(page.get_by_role("button", name="Remove the filter Type: POCSAG pager")).to_be_visible()
    assert everything(page) == stored(viewer, f"{ORDINARY} AND p.name='pocsag'")
    visit(page, viewer, "#/search?q=type:pocsag")
    expect(page.get_by_role("button", name="Remove the filter Type: POCSAG pager")).to_be_visible()


def quick_changes_add_up(page: Page, viewer: Viewer) -> None:
    visit(page, viewer)
    settled(page)
    with held(viewer):
        page.get_by_role("checkbox", name="Messages", exact=True).check()
        page.get_by_role("checkbox", name="Check failed", exact=True).check()
        box(page).fill("example")
        page.get_by_role("checkbox", name="No check", exact=True).check()
    expect(page).to_have_url(re.compile("q=example"))
    wanted = "e.kind='message' AND e.checked IN ('failed','none') AND p.name='example'"
    assert everything(page) == stored(viewer, wanted), "a change was lost"
    for name in ("Messages", "Check failed", "No check"):
        expect(page.get_by_role("checkbox", name=name, exact=True)).to_be_checked()


def a_change_right_after_another(
    page: Page, viewer: Viewer, address: str, first: list[str], second: list[str], where: str
) -> None:
    """A filter can be used for as long as it is on the page, also just before it is drawn again."""
    wanted = stored(viewer, where)
    for moment in ("at once", "a task later", "1 ms later"):
        visit(page, viewer, address)
        settled(page)
        page.evaluate(TWO_CHANGES, [first, second, moment])
        expect(count(page), f"the second change, {moment}").to_have_text(f"{len(wanted):,} items")


def two_kinds(page: Page, viewer: Viewer) -> None:
    a_change_right_after_another(
        page,
        viewer,
        "#/search",
        ["f-kind-message"],
        ["f-kind-call"],
        "e.kind IN ('message','call')",
    )


def timeout_and_retry(page: Page, viewer: Viewer) -> None:
    visit(page, viewer)
    settled(page)
    late = f"504 for {SEARCH}"
    viewer.expected.add(late)
    with held(viewer):
        search(page, "kettle")
        problem = page.get_by_role("alert").filter(has_text="The database took too long.")
        expect(problem).to_be_visible(timeout=20_000)
        expect(box(page)).to_have_value("kettle")
        assert "q=kettle" in page.url
    page.get_by_role("button", name="Try again").click()
    assert everything(page) == stored(viewer, "d.text ILIKE '%%kettle%%'")
    viewer.expected.remove(late)


def mistakes(page: Page, viewer: Viewer) -> None:
    wrong = f"400 for {SEARCH}"
    viewer.expected.add(wrong)
    visit(page, viewer, "#/search?q=kettle")
    before = everything(page)
    search(page, 'lamp "wool hat')
    expect(page.locator("#q-problem")).to_have_text("This quote is not closed.")
    selected = "node => node.value.slice(node.selectionStart, node.selectionEnd)"
    assert box(page).evaluate(selected) == '"wool hat'
    assert shown(page) == before, "a mistake took the old results away"
    assert "q=kettle" in page.url
    # One character that is two for the browser must not move the place of a mistake or of a part.
    search(page, '\U0001d11ex lamp "wool')
    expect(page.locator("#q-problem")).to_have_text("This quote is not closed.")
    expect(page.locator("#q-problem")).to_be_visible()
    assert box(page).evaluate(selected) == '"wool'
    search(page, "\U0001d11ex blue kettle")
    page.get_by_role("button", name="Remove the filter The word \U0001d11ex").click()
    expect(box(page)).to_have_value("blue kettle")
    assert everything(page) == before
    search(page, "snr>=5")
    page.get_by_role("button", name="Search the last day with items").click()
    settled(page)
    assert everything(page) == stored(viewer, f"{ORDINARY} AND e.snr_db>=5")
    # A name that nobody knows is refused, and never left out in silence.
    visit(page, viewer, "#/search?type=pocsag&colour=blue")
    expect(page.get_by_text("Search has no filter called colour.").first).to_be_visible()
    assert not shown(page)
    viewer.expected.remove(wrong)


def restarted_viewer(page: Page, viewer: Viewer) -> None:
    """A list from before a restart cannot go on. The page says so and keeps the search."""
    with TemporaryDirectory() as folder, socket.create_server(("127.0.0.1", 0)) as listener:
        dsn = servers.as_reader(viewer.pg.info.dsn)
        own = page.context.browser.new_context()  # this other server is another site to the runner
        try:
            other = own.new_page()
            with servers.viewer(Path(folder), dsn, listener=listener) as url:
                other.goto(url + "#/search?type=pocsag")
                settled(other)
                before = shown(other)
                counting = own.new_page()
                counting.add_init_script(HOLD + ";" + WAIT)
                counting.goto(url + "#/search?type=pocsag")
                expect(rows(counting)).to_have_count(50)
            with servers.viewer(Path(folder), dsn, listener=listener) as restarted:
                assert restarted == url
                other.get_by_role("button", name="Show more").click()
                expect(other.get_by_role("heading", name="This list has expired")).to_be_visible()
                assert shown(other) == before, "the rows went away"
                other.get_by_role("button", name="Load the list again").click()
                assert everything(other) == stored(viewer, f"{ORDINARY} AND p.name='pocsag'")
                counting.evaluate("window.letGo()")
                expired = counting.get_by_role("heading", name="This list has expired")
                expect(expired).to_be_visible()
                assert shown(counting) == before
                counting.get_by_role("button", name="Load the list again").click()
                settled(counting)
        finally:
            own.close()


def arrivals(page: Page, viewer: Viewer) -> None:
    page.clock.install()
    visit(page, viewer, "#/search")
    settled(page)
    page.get_by_role("button", name="Show more").click()
    expect(rows(page)).to_have_count(100)
    rows(page).nth(60).scroll_into_view_if_needed()
    before, place = shown(page), rows(page).nth(60).bounding_box()
    arrive(viewer, "arrived", "Just in: one", "Just in: two")
    catch_up(viewer)
    page.clock.fast_forward(31_000)
    news = page.locator(".news")
    expect(news).to_contain_text("2 new items")
    assert shown(page) == before
    assert rows(page).nth(60).bounding_box() == place, "the notice moved the rows"
    news.get_by_role("button", name="Load again").click()
    expect(rows(page).first).to_contain_text("Just in: two")
    assert shown(page)[2:] == before[:48]
    expect(news).to_be_empty()


def numbers_of_this_list(page: Page, viewer: Viewer) -> None:
    """What arrives after the first page is in no number and in no action."""
    visit(page, viewer)
    settled(page)
    page.evaluate(ACTIONS)
    page.evaluate(WAIT)
    messages = stored(viewer, "e.kind='message'")
    page.get_by_role("checkbox", name="Messages", exact=True).check()
    expect(page).to_have_url(re.compile("kind=message"))
    expect(rows(page)).to_have_count(50)
    assert len(messages) > 50, "the list must be too short to count itself"
    settled(page, "pending")
    arrive(viewer, "before the count", "Too late: one", "Too late: two")
    page.evaluate("window.letGo()")
    settled(page)
    expect(count(page)).to_have_text(f"{len(messages)} items")
    arrive(viewer, "before the action", "Too late: three")
    acts = page.get_by_role("group", name="Do something with the items")
    acts.get_by_role("button", name=f"Tag {len(messages)} items").click()
    [given] = page.evaluate("window.given")
    assert (given["items"], given["count"]) == (None, len(messages))
    # The marker that the action gets has all three behind it, so it stands for the same items.
    ask = """async (marker) => (await fetch('/api/v1/search/arrivals?' + new URLSearchParams(
        { marker, filter: JSON.stringify({ kinds: ['message'] }) }))).json()"""
    assert page.evaluate(ask, given["marker"]) == {"count": 3, "state": "exact"}
    assert everything(page) == messages
    expect(count(page)).to_have_text(f"{len(messages)} items")
    catch_up(viewer)


def every_state_of_two_counts(page: Page, viewer: Viewer) -> None:
    """No count may wait for an answer that nobody asked for, whatever happened before."""
    expired = {f"410 for {SEARCH}", f"410 for {SEARCH}/count"}
    viewer.expected.update(expired)
    land(page, viewer)
    ordinary, frames = len(stored(viewer, ORDINARY)), len(stored(viewer, "NOT " + ORDINARY))
    wanted = {
        "all": {"count": f"{ordinary:,}", "routine": f"{frames:,} routine frames hidden"},
        "messages": {"count": f"{len(stored(viewer, "e.kind='message'")):,}", "routine": ""},
    }
    found = page.evaluate(COUNTS, wanted)
    assert found["ran"] == 2 * 3 * 3 * 10
    problems = found["problems"]
    assert not problems, f"{len(problems)} problems:\n" + "\n".join(problems[:30])
    viewer.expected.difference_update(expired)


def leave(page: Page) -> None:
    page.evaluate("(to) => { location.hash = to; }", NOWHERE)
    nowhere(page).wait_for()


def come_back(page: Page) -> None:
    page.evaluate("history.back()")
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()


def left_and_back(page: Page, viewer: Viewer) -> None:
    """Leaving while any one request is open, and coming back, gives the page of who never left."""
    messages = page.get_by_role("checkbox", name="Messages", exact=True)
    calls = page.get_by_role("checkbox", name="Calls", exact=True)
    more = page.get_by_role("button", name="Show more")

    def text_and_filter() -> None:
        box(page).fill("EX-TG7 EX-101")
        calls.check()

    # What is done once the page is there, and the requests that are held.
    cases: dict[str, tuple[Callable[[], Any] | None, tuple[str, ...]]] = {
        "the first rows": (None, ("page",)),
        "the count": (None, ("count",)),
        "the count of routine frames": (None, ("routine",)),
        "the identities": (None, ("identities",)),
        "the types and receivers": (None, ("choices",)),
        "all but the rows": (None, ("count", "routine", "identities", "choices")),
        "further rows": (more.click, ("page",)),
        "a search by a filter": (messages.check, ("page",)),
        "a search by text": (lambda: search(page, "EX-101"), ("page",)),
        "a search by both": (text_and_filter, ("page",)),
        "the answer to a mistake": (lambda: search(page, 'EX-TG7 "wool'), ("page",)),
        "text that was not sent": (lambda: box(page).fill("half a wo"), ()),
    }
    wrong = f"400 for {SEARCH}"
    viewer.expected.add(wrong)
    problems = []

    def start(names: tuple[str, ...]) -> None:
        """Nothing is kept from the case before, the lists of types and receivers included."""
        land(page, viewer)
        page.evaluate(HOLD_THESE, names)
        page.evaluate("location.hash = '#/search?q=EX-TG7'")
        expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()

    def ready() -> None:
        settled(page)
        expect(page.locator(".who").first).to_be_visible()
        expect(page.locator("#f-receiver-EX-Receiver-1")).to_be_visible()
        page.evaluate(QUIET)

    def same(case: str, wanted: dict[str, Any]) -> None:
        for _ in range(60):
            page.evaluate(QUIET)
            found = page.evaluate(STATE)
            if found == wanted:
                return
            page.wait_for_timeout(50)
        lines = [
            {
                f"{name}: {one}"
                for name in state
                for one in (
                    state[name].splitlines() if isinstance(state[name], str) else state[name]
                )
            }
            for state in (found, wanted)
        ]
        problems.append(f"{case}: more {lines[0] - lines[1]}, missing {lines[1] - lines[0]}")

    for name, (act, held) in cases.items():
        start(())
        ready()
        assert more.is_visible(), "the list is too short for further rows"
        if act:
            before = page.evaluate(STATE)
            act()
            wait_for(page, lambda old=before: page.evaluate(STATE) != old, "nothing changed")
            page.evaluate(QUIET)
            page.wait_for_timeout(300)
        page.evaluate(QUIET)
        never_left = page.evaluate(STATE)
        for times_left, answered in ((1, "away"), (1, "back"), (2, "back")):
            start(() if act else held)
            if act:
                ready()
                page.evaluate(HOLD_THESE, held)
                act()
            for one in held:
                wait_for(
                    page, lambda one=one: page.evaluate("(n) => window.open_[n]", one) > 0, one
                )
            page.evaluate(QUIET)
            for _ in range(times_left):
                leave(page)
                if answered == "away":
                    page.evaluate("window.letGo('go')")
                    page.evaluate(QUIET)
                come_back(page)
                page.evaluate(QUIET)
            page.evaluate("window.letGo('go')")
            same(f"{name}, left {times_left}, answered when {answered}", never_left)

    # A mistake stops the list for a moment too, and the identities go on after it.
    start(())
    ready()
    search(page, 'EX-TG7 "wool')
    expect(page.locator("#q-problem")).to_have_text("This quote is not closed.")
    expect(page.locator("#q-problem")).to_be_visible()
    page.evaluate(QUIET)
    never_held = page.evaluate(STATE)
    start(("identities",))
    settled(page)
    search(page, 'EX-TG7 "wool')
    expect(page.locator("#q-problem")).to_have_text("This quote is not closed.")
    expect(page.locator("#q-problem")).to_be_visible()
    page.evaluate("window.letGo('go')")
    same("a mistake while the identities are asked for", never_held)
    viewer.expected.remove(wrong)

    # Back from a search by text and filter shows the search before, in its boxes too.
    start(())
    ready()
    before = page.evaluate(STATE)
    text_and_filter()
    expect(page).to_have_url(re.compile("kind=call"))
    settled(page)
    page.evaluate("history.back()")
    expect(page).not_to_have_url(re.compile("kind=call"))
    same("Back from a search by both", before)

    # A dialog belongs to the page under it. Its Save would change the address of the next one.
    dialog = page.get_by_role("dialog", name="Choose a time range")
    page.get_by_role("button", name="Choose a time range").click()
    expect(dialog).to_be_visible()
    leave(page)
    page.evaluate(QUIET)
    if dialog.count():
        problems.append("a dialog stayed over another screen")
        page.keyboard.press("Escape")
    come_back(page)
    same("Back to a page that had a dialog", before)

    # Identities that failed can be asked for again.
    start(("identities",))
    settled(page)
    page.evaluate("window.letGo('fail')")
    again = page.get_by_role("button", name="Load the identities")
    try:
        again.click()
        same("identities that failed", before)
    except PlaywrightError:
        problems.append("identities that failed: no button")
    assert not problems, f"{len(problems)} problems:\n" + "\n".join(one[:900] for one in problems)


def news_after_coming_back(page: Page, viewer: Viewer) -> None:
    """The look for new items goes on when the reader comes back, and does not start all over."""
    page.clock.install()
    visit(page, viewer)
    settled(page)
    page.evaluate(QUIET)
    before, news = page.evaluate(STATE)["keys"], page.locator(".news")
    # Hold the request before the commit. Its hint wakes the list without a timer tick.
    from tools.viewer.check_player import until

    page.evaluate(HOLD_THESE, ["arrivals"])
    arrive(viewer, "news one", "Just now: one")
    until(page, "window.open_.arrivals > 0")
    leave(page)
    page.clock.fast_forward(31_000)
    page.evaluate("window.letGo('go')")
    come_back(page)
    expect(news).to_contain_text("1 new item")
    # The time also passes while another screen is open.
    leave(page)
    arrive(viewer, "news two", "Just now: two")
    page.clock.fast_forward(31_000)
    come_back(page)
    expect(news).to_contain_text("2 new items")
    # With no change the previous notice stays. A hint while away wakes the
    # list on return even before the next poll, without replacing any rows.
    leave(page)
    come_back(page)
    page.evaluate(QUIET)
    expect(news).to_contain_text("2 new items")
    leave(page)
    arrive(viewer, "news three", "Just now: three")
    come_back(page)
    expect(news).to_contain_text("3 new items")
    assert page.evaluate(STATE)["keys"] == before
    settled(page)
    catch_up(viewer)


def resized(page: Page, viewer: Viewer) -> None:
    """The filters can be reached at every width, whichever width the page was opened at."""
    size = page.viewport_size
    assert size
    width = lambda pixels: page.set_viewport_size({"width": pixels, "height": size["height"]})
    summary = page.locator(".filters > summary")
    calls = page.get_by_role("checkbox", name="Calls", exact=True)
    for first in (800, 1200):
        width(first)
        visit(page, viewer)
        settled(page)
        for pixels, opened in ((800, False), (1200, False), (900, True), (901, False), (800, True)):
            if pixels == 901:
                # A quick trip through wide before the next paint can leave focus on
                # the summary. Keep it there even if Chromium blurs it at 901.
                summary.evaluate("""button => {
                  window.addEventListener('resize', function keepFocus() {
                    if (innerWidth !== 800) return;
                    window.removeEventListener('resize', keepFocus, true);
                    button.focus();
                  }, true);
                }""")
            width(pixels)
            if pixels > 900:
                expect(calls).to_be_visible()
                expect(summary).to_be_hidden()
                continue
            if pixels == 800 and opened:
                expect(summary).to_be_focused()
            expect(calls).to_be_hidden()
            expect(summary).to_be_visible()
            if opened:
                summary.click()
                expect(calls).to_be_visible()
    # A box that has the focus is not closed under the reader's hands.
    width(1200)
    tag = page.get_by_role("textbox", name="Name of a tag")
    tag.fill("wea")
    width(800)
    expect(summary).to_be_visible()
    expect(tag).to_be_focused()
    expect(tag).to_have_value("wea")
    page.set_viewport_size(size)


def how_many(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/search?type=pocsag&kind=message&check=failed")
    settled(page)
    page.evaluate(ACTIONS)
    page.get_by_role("checkbox", name="Select all").check()
    page.get_by_role("checkbox", name="15 selected").uncheck()
    acts = page.get_by_role("group", name="Do something with the items")
    names = ("Tag", "Export", "Map", "Queue", "Make a rule for")
    expect(acts).to_contain_text("With all 15 items")
    for name in names:
        expect(acts.get_by_role("button", name=f"{name} 15 items", exact=True)).to_be_visible()
    acts.get_by_role("button", name="Tag 15 items").click()
    for i in range(3):
        page.get_by_role("checkbox", name=re.compile("^Select: ")).nth(i).check()
    # This selection contains only messages. All the other actions keep every item.
    expect(acts.get_by_role("button", name="Queue")).to_have_count(0)
    for name in ("Tag", "Export", "Map", "Make a rule for"):
        expect(acts.get_by_role("button", name=f"{name} 3 items", exact=True)).to_be_visible()
    acts.get_by_role("button", name="Tag 3 items").click()
    whole, some = page.evaluate("window.given")
    assert whole["items"] is None
    assert whole["count"] == 15
    assert whole["marker"]
    assert whole["address"]["filters"] == {
        "type": ["pocsag"],
        "kind": ["message"],
        "check": ["failed"],
    }
    assert [one["key"] for one in some["items"]] == shown(page)[:3]


def states_of_the_count(page: Page, viewer: Viewer) -> None:
    looks: dict[str, tuple[Any, ...]] = {}

    def look(state: str) -> str:
        settled(page, state, 60_000)
        style = "node => { const s = getComputedStyle(node); return [s.color, s.fontWeight, s.fontStyle, s.borderBottomStyle] }"
        looks[state] = tuple(count(page).evaluate(style))
        return count(page).inner_text()

    visit(page, viewer)
    look("exact")
    with slow(viewer, 0.02):
        visit(page, viewer, "#/search?length=1..")
        assert look("pending") == "Counting"
        assert "so far, still counting" in look("working")
        # Rows come in several answers here, and still are the whole list in order.
        settled(page, timeout=60_000)
        wanted = stored(viewer, f"{ORDINARY} AND e.seconds>=1")
        assert len(wanted) > 100
        expect(count(page)).to_have_text(f"{len(wanted)} items")
        assert shown(page) == wanted[:50]
        page.get_by_role("button", name="Show more").click()
        expect(rows(page)).to_have_count(100, timeout=60_000)
        assert shown(page) == wanted[:100]
    with slow(viewer, 0.004):
        visit(page, viewer, "#/search?field.nothing=1")
        expect(page.locator(".looking")).to_contain_text("Nothing found yet. Looked back to")
        page.get_by_role("button", name="Stop", exact=True).click()
        expect(page.get_by_text("Stopped. Looked back to")).to_be_visible()
        page.get_by_role("button", name="Keep looking").click()
        expect(page.get_by_role("heading", name="Nothing matched")).to_be_visible(timeout=60_000)
    arrive(viewer, "unread", "one more kettle")
    visit(page, viewer, "#/search?q=kettle")
    assert "More may appear" in look("stale")
    visit(page, viewer, "#/search?q=nosuchwordhere")
    expect(page.get_by_role("heading", name="Nothing found yet")).to_be_visible()
    catch_up(viewer)
    page.get_by_role("button", name="Check again").click()
    expect(page.get_by_role("heading", name="Nothing matched")).to_be_visible()
    viewer.pg.execute(
        """INSERT INTO event(id,t,sample_start,freq_hz,uid,event_key_bytes,recording_id,seconds,
            bandwidth_hz,snr_db,level_db,protocol_id,decoder_id,kind,checked,encrypted,frame_type,fields,raw)
        OVERRIDING SYSTEM VALUE SELECT m.id+n,e.t-n*interval '1 millisecond',e.sample_start,e.freq_hz,
            md5('copy '||n)::uuid,decode(md5('copy '||n)||md5('more '||n),'hex'),e.recording_id,e.seconds,
            e.bandwidth_hz,44,e.level_db,e.protocol_id,e.decoder_id,e.kind,e.checked,e.encrypted,e.frame_type,
            e.fields,e.raw
        FROM event e, (SELECT max(id) AS id FROM event) m, generate_series(1,10001) n
        WHERE e.id=(SELECT min(id) FROM event WHERE kind='signal')"""
    )
    visit(page, viewer, "#/search?snr=44..")
    assert look("at least") == "10,000+ items"
    assert len(set(looks.values())) == len(looks), f"two states look alike: {looks}"


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.add_init_script(WATCH)
    page.add_init_script(HOLD)
    for part in (
        rows_before_counts,
        copied_frequency,
        same_items_elsewhere,
        one_radio,
        links_from_other_screens,
        names_of_types,
        replaced_search,
        quick_changes_add_up,
        two_kinds,
        timeout_and_retry,
        mistakes,
        how_many,
        restarted_viewer,
        arrivals,
        numbers_of_this_list,
        every_state_of_two_counts,
        left_and_back,
        news_after_coming_back,
        resized,
        times,
        recorded_night,
        query_aids,
        ordering,
        discover,
        states_of_the_count,  # last, because it adds ten thousand items
    ):
        try:
            part(page, viewer)
        except Exception as error:
            error.add_note(f"in {part.__name__}")
            raise


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.goto(viewer.url)
    expect(page.get_by_role("heading", name="Home", level=1)).to_be_visible()
    page.keyboard.press("g")
    page.keyboard.press("s")
    expect(count(page)).to_have_attribute("data-state", "exact")
    page.keyboard.press("/")
    expect(box(page)).to_be_focused()
    page.keyboard.type("dmr-radio::EX-101")
    page.keyboard.press("Enter")
    expect(count(page)).to_have_text("8 items")
    keys = shown(page)
    for i in range(3):
        page.keyboard.press("j")
        expect(rows(page).nth(i)).to_be_focused()
    page.keyboard.press("k")
    expect(rows(page).nth(1)).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.get_by_role("complementary", name="Details")).to_be_visible()
    assert f"item={keys[1]}" in page.url
    assert "rec=" in page.url
    page.keyboard.press("Escape")
    expect(page.get_by_role("complementary", name="Details")).to_be_hidden()
    expect(rows(page).nth(1)).to_be_focused()
    assert shown(page) == keys
    # A filter is chosen with Space, and the focus stays on it.
    calls = page.get_by_role("checkbox", name="Calls", exact=True)
    page.keyboard.press("/")
    viewer.tab_to(page, calls)
    page.keyboard.press("Space")
    expect(count(page)).to_have_text("5 items")
    expect(calls).to_be_focused()
    expect(calls).to_be_checked()
    page.go_back()  # as Alt and Left do. A browser without a window has no such key
    expect(count(page)).not_to_have_text("5 items")
    expect(box(page)).to_have_value("")
    quoted_terms(page)


def quoted_terms(page: Page) -> None:
    box(page).focus()
    for prefix in ('tag:"sample marker" ', '"blue kettle" '):
        page.keyboard.type(prefix + "sn")
        choice = page.get_by_role("option", name="snr>=", exact=True)
        expect(choice).to_be_visible()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        expect(choice).to_have_attribute("aria-selected", "true")
        page.keyboard.press("Enter")
        expect(box(page)).to_have_value(prefix + "snr>=")
        expect(box(page)).to_be_focused()
        page.keyboard.press("Control+a")
        page.keyboard.press("Backspace")

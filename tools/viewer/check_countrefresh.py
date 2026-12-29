"""Keep an item open while its second invented reception is indexed."""

from playwright.sync_api import Page, expect

from tools.viewer.check_player import until
from tools.viewer.check_search import catch_up, prepare, visit
from tools.viewer.run import Viewer

# Let the real API answer, but hold one body after it has arrived so it can land
# even after the panel aborts its request. Count starts, including cancelled ones.
WATCH = """{
  const real = window.fetch;
  window.starts = [];
  window.answers = [];
  window.fetch = async (url, options) => {
    if (!new URL(url, location.href).pathname.endsWith('/receptions')) return real(url, options);
    window.starts.push(performance.now());
    const reply = await real(url, options);
    const body = await reply.json();
    reply.json = async () => {
      window.answers.push(performance.now());
      if (window.answers.length === 3) {
        await new Promise(done => { window.releaseBody = done; });
      }
      return body;
    };
    return reply;
  };
}"""


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    (key, first), (_, second) = viewer.pg.execute("""SELECT e.event_key,r.uid FROM document d
        JOIN event e ON e.id=d.event_id JOIN recording r ON r.id=e.recording_id
        WHERE d.text='Heard twice 0' ORDER BY r.uid""").fetchall()
    # The read-only viewer has no worker. Leave one recording for catch_up below.
    with viewer.pg.transaction():
        viewer.pg.execute("DELETE FROM viewer_derived.reception WHERE recording=%s", (second,))
        viewer.pg.execute(
            "DELETE FROM viewer_derived.loaded WHERE step='receptions' AND recording=%s", (second,)
        )
    page.clock.install()
    page.add_init_script(WATCH)
    page.set_viewport_size({"width": 1440, "height": 560})
    visit(page, viewer, f"#/search?q=Heard&item={key}&rec={first.hex}")
    box = page.get_by_role("group", name="Compare receptions")
    progress = box.get_by_text("Still checking recordings. Counts may change.")
    expect(progress).to_be_visible()
    expect(box).to_contain_text("1 reception, 1 transmission")
    until(page, "window.starts.length >= 2")
    until(page, "!!window.releaseBody")
    delays = page.evaluate("window.starts.slice(1).map((t, i) => t - window.answers[i])")
    assert len(delays) == 2 and 0 < delays[0] < delays[1]
    close = page.get_by_role("button", name="Close details")
    if keys:
        page.keyboard.press("Escape")
    else:
        close.click()
    expect(box).to_have_count(0)
    before = page.evaluate("window.starts.length")
    page.evaluate("window.releaseBody()")
    page.clock.fast_forward(60_000)
    assert page.evaluate("window.starts.length") == before, "rechecked a dismissed panel"
    expect(box).to_have_count(0)

    target = page.locator(f"#view [data-key='{key}'] [data-open]")
    if keys:
        viewer.tab_to(page, target, most=250)
        toggle = page.get_by_role("button", name="Collapse sidebar")
        expect(toggle).to_be_in_viewport()
        assert toggle.evaluate("""button => {
            const {left, top, width, height} = button.getBoundingClientRect();
            return !document.elementsFromPoint(left + width / 2, top + height / 2)
                .some(el => el.closest('#side a'));
        }"""), "The sidebar toggle overlaps a navigation link"
        page.keyboard.press("Enter")
    else:
        target.click()
    expect(progress).to_be_visible()
    expect(box).to_contain_text("1 reception, 1 transmission")
    panel = page.locator("#panel")
    until(page, "document.querySelector('#panel').scrollHeight > 600")
    top = panel.evaluate("node => { node.scrollTop = 60; return node.scrollTop; }")
    assert top > 0
    page.evaluate("window.place = document.activeElement")
    catch_up(viewer)
    until(
        page, "!document.querySelector('#panel').innerText.includes('Still checking')", timeout=20
    )
    expect(progress).to_have_count(0)
    expect(box).to_contain_text("2 receptions, 1 transmission")
    assert page.evaluate("window.place === document.activeElement")
    assert panel.evaluate("node => node.scrollTop") == top
    before = page.evaluate("window.starts.length")
    page.clock.fast_forward(60_000)
    assert page.evaluate("window.starts.length") == before, "rechecked a completed summary"
    box.scroll_into_view_if_needed()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)

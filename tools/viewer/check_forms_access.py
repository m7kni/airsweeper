"""Exercise the viewer's accessible range errors and Sweep sort state in Chromium."""

import os
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data.sweep import fill
from tools.viewer.check_live_fields import empty_live
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer


def shot(page: Page, viewer: Viewer, name: str) -> None:
    if folder := os.getenv("FORMS_SHOTS"):
        page.screenshot(path=Path(folder) / f"{name}-{viewer.theme}.png", full_page=True)


def linked(control: Locator, words: str) -> None:
    assert control.get_attribute("aria-invalid") == "true", f"{words} Field not marked invalid."
    expect(control).to_have_accessible_description(re.compile(re.escape(words)))


def cleared(*controls: Locator) -> None:
    for control in controls:
        assert control.get_attribute("aria-invalid") is None
        assert control.get_attribute("aria-describedby") is None


def applied(page: Page, name: str, expected: str) -> None:
    until(page, "key => new URLSearchParams(location.hash.split('?')[1]).has(key)", arg=name)
    assert parse_qs(urlsplit(page.url).fragment.split("?")[1])[name] == [expected]


def mobile_zone(page: Page, viewer: Viewer) -> None:
    page.set_viewport_size({"width": 320, "height": 640})
    visit(page, viewer, "#/nowhere")
    zone = page.locator("#zone")
    shot(page, viewer, "mobile")
    assert page.get_by_role("combobox", name="Times in", exact=True).count() == 1, (
        f"Mobile timezone combobox has no Times in name: {zone.aria_snapshot().splitlines()[0]}"
    )


def search_band(page: Page, viewer: Viewer) -> None:
    visit(page, viewer)
    settled(page)
    band = page.get_by_role("group", name="Frequency (MHz)")
    alert = band.get_by_role("alert", include_hidden=True)
    empty_live(alert, "Search frequency alert")
    low = band.get_by_role("textbox", name="From, in MHz", exact=True)
    high = band.get_by_role("textbox", name="Below, in MHz", exact=True)
    hint = band.get_by_text("For one channel", exact=False)
    hint.evaluate("hint => { hint.id = 'example-guide'; }")
    low.evaluate("input => input.setAttribute('aria-describedby', 'example-guide')")
    low.fill("151")
    high.fill("150")
    submit = band.get_by_role("button", name="Set", exact=True)
    submit.click()
    shot(page, viewer, "search")
    words = "The first frequency must be the lower one."
    expect(alert).to_have_text(words)
    linked(low, words)
    linked(high, words)
    low.fill("bad")
    empty_live(alert, "Cleared Search frequency alert")
    assert low.get_attribute("aria-describedby") == "example-guide"
    assert low.get_attribute("aria-invalid") is None
    cleared(high)
    submit.click()
    linked(low, "Write the frequency as a number.")
    cleared(high)
    low.fill("149")
    submit.click()
    applied(page, "freq", "149000000..150000000")
    settled(page)


def calls_length(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/calls")
    settled(page)
    length = page.get_by_role("group", name="Length (seconds)")
    low = length.get_by_role("textbox", name="Length from, in seconds", exact=True)
    high = length.get_by_role("textbox", name="Length below, in seconds", exact=True)
    alert = length.locator("..").get_by_role("alert", include_hidden=True)
    empty_live(alert, "Calls length alert")
    low.fill("8")
    high.fill("7")
    high.press("Enter")
    shot(page, viewer, "calls")
    words = "The first length must be the shorter one."
    expect(alert).to_have_text(words)
    linked(low, words)
    linked(high, words)
    high.fill("9")
    empty_live(alert, "Cleared Calls length alert")
    cleared(low, high)
    high.press("Enter")
    applied(page, "length", "8..9")
    settled(page)


def analysis_period(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/analysis")
    first = page.get_by_role("group", name="First", exact=True)
    band = first.get_by_label("Band in MHz")
    other = page.get_by_role("group", name="Second", exact=True).get_by_label("Band in MHz")
    compare = page.get_by_role("button", name="Compare", exact=True)
    band.fill("150..151..152")
    compare.click()
    shot(page, viewer, "analysis")
    linked(band, "Use two band edges")
    cleared(other)
    band.fill("150..151")
    cleared(band)
    compare.click()
    applied(page, "freq", "150000000..151000000")
    expect(band).to_have_value("150..151")
    start, end = first.get_by_label("From"), first.get_by_label("Before")
    original = end.input_value()
    end.fill(start.input_value())
    compare.click()
    for control in (start, end):
        linked(control, "The start must be before the end.")
    end.fill(original)
    cleared(start, end)


def recordings_range(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/recordings")
    form = page.get_by_role("search", name="Recordings")
    alert = form.get_by_role("alert", include_hidden=True)
    empty_live(alert, "Recordings length alert")
    low = form.get_by_label("At least, minutes")
    high = form.get_by_label("At most, minutes")
    low.fill("4")
    high.fill("3")
    submit = form.get_by_role("button", name="Search", exact=True)
    submit.click()
    shot(page, viewer, "recordings")
    words = "The minimum length cannot exceed the maximum."
    expect(alert).to_have_text(words)
    expect(high).to_be_focused()
    linked(low, words)
    linked(high, words)
    high.fill("5")
    empty_live(alert, "Cleared Recordings length alert")
    cleared(low, high)
    submit.click()
    applied(page, "max_seconds", "300")


def time_dialog(page: Page, viewer: Viewer) -> None:
    visit(page, viewer)
    settled(page)
    page.get_by_role("button", name="Choose a time range").click()
    dialog = page.get_by_role("dialog", name="Choose a time range")
    alert = dialog.get_by_role("alert", include_hidden=True)
    empty_live(alert, "Time dialog alert")
    left, right = dialog.get_by_label("From"), dialog.get_by_label("Before")
    left.fill("2025-10-26T05:00")
    right.fill("2025-10-26T04:00")
    right.press("Enter")
    shot(page, viewer, "dialog")
    words = "The start must be before the end."
    expect(alert).to_have_text(words)
    linked(left, words)
    linked(right, words)
    right.fill("2025-10-26T06:00")
    empty_live(alert, "Cleared time dialog alert")
    cleared(left, right)
    right.press("Enter")
    expect(dialog).to_be_hidden()
    applied(page, "to", "2025-10-26T06:00:00.000Z")


def failed_search_save(page: Page, viewer: Viewer) -> None:
    visit(page, viewer)
    settled(page)
    viewer.tab_to(page, page.get_by_role("button", name="Save this search"))
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="Save this search")
    expect(dialog.get_by_label("Name")).to_be_focused()
    page.keyboard.insert_text("Example search")
    save = dialog.get_by_role("button", name="Save", exact=True)
    viewer.tab_to(page, save)
    path = "/api/v1/edits/saved-searches"
    viewer.expected.add(f"403 for {path}")  # The disposable viewer is read only.
    with page.expect_response(lambda response: response.url.endswith(path)) as reply:
        page.keyboard.press("Enter")
    assert reply.value.status == 403
    expect(dialog.get_by_role("alert")).to_be_visible()
    expect(save, "A rejected search save must leave focus on Save").to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()


def pending_edit(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/nowhere")
    page.get_by_role("heading", name="Not found").wait_for()
    # Use the shipped editor and hold only its save callback, so response timing is controlled.
    page.evaluate("""async () => {
      const { edit } = await import('/core/dialog.js');
      const { field, FieldError } = await import('/core/parts.js');
      window.editAttempts = 0;
      edit({ title: 'Example edit', body: [
        field('Name', { name: 'name', value: 'Example' }),
        field('Label', { name: 'label' }),
        field('Hidden', { name: 'hidden', type: 'hidden' }),
      ], onSave: () => new Promise((_, reject) => {
        window.editAttempts++;
        window.rejectEdit = (validation) => reject(validation
          ? new FieldError('Check both fields.', 'absent', 'hidden', 'name', 'label')
          : new Error('Could not save.'));
      }) });
    }""")
    dialog = page.get_by_role("dialog", name="Example edit")
    save = dialog.get_by_role("button", name="Save", exact=True)
    alert = dialog.get_by_role("alert")
    viewer.tab_to(page, save)
    page.keyboard.press("Enter")
    # Let the browser process changes to focusability before observing pending focus.
    page.evaluate(
        "() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
    )
    expect(save, "Pending save dropped keyboard focus from Save").to_be_focused()
    expect(save).to_be_disabled()
    page.keyboard.press("Enter")
    bounds = save.bounding_box()
    assert bounds is not None
    page.mouse.click(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
    assert page.evaluate("window.editAttempts") == 1, "A pending save was submitted again"
    page.evaluate("window.rejectEdit(false)")
    expect(alert).to_have_text("Could not save.")
    expect(save).to_be_enabled()
    expect(save).to_be_focused()

    name = dialog.get_by_role("textbox", name="Name")
    page.keyboard.press("Enter")
    assert page.evaluate("window.editAttempts") == 2
    page.evaluate("window.rejectEdit(true)")
    expect(alert).to_have_text("Check both fields.")
    expect(name).to_be_focused()
    expect(name).to_have_value("Example")
    linked(name, "Check both fields.")
    linked(dialog.get_by_role("textbox", name="Label"), "Check both fields.")

    viewer.tab_to(page, save)
    page.keyboard.press("Enter")
    assert page.evaluate("window.editAttempts") == 3
    page.keyboard.press("Shift+Tab")
    cancel = dialog.get_by_role("button", name="Cancel", exact=True)
    expect(cancel).to_be_focused()
    page.evaluate("window.rejectEdit(true)")
    expect(alert).to_have_text("Check both fields.")
    expect(cancel).to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog).to_be_hidden()


def cursors(page: Page, viewer: Viewer) -> None:
    # Mount the production control with one invented plot pixel. No recording or raw clip is needed.
    visit(page, viewer, "#/nowhere")
    page.get_by_role("heading", name="Not found").wait_for()
    page.evaluate("""async () => {
      const { cursors } = await import('/core/cursors.js');
      const style = document.createElement('link');
      style.rel = 'stylesheet';
      style.href = '/screens/measure.css';
      await new Promise(done => { style.onload = done; document.head.append(style); });
      const one = { first: 0, samples: 128, start: 0, stop: 128, low: 1000, high: 2000,
        lower: 1000, upper: 2000, contrast: 1 };
      const plot = { values: 'AA==', rows: 1, columns: 1, low_hz: 1500, bin_hz: 1000,
        first_row_second: 0.064, row_seconds: 0.128, resolution_seconds: 0.128,
        resolution_hz: 1000, level_low: -100, level_step: 1 };
      const trace = { frequency_hz: [1500], resolution_seconds: 0.001,
        first_point_second: 0.064, point_seconds: 0.128 };
      document.querySelector('main').replaceChildren(cursors(one, 1000, trace, plot,
        { palette: 'Grey', floor: -100, ceiling: 0 }).element);
    }""")
    start, stop = page.get_by_label("Start sample"), page.get_by_label("Stop sample")
    alert = page.locator(".ms-body").get_by_role("alert", include_hidden=True)
    empty_live(alert, "Cursor alert")
    selection = page.get_by_role("status", name="Selection", include_hidden=True)
    selection.evaluate("node => { window.cursorSelection = node; }")
    start.fill("32")
    stop.fill("16")
    shot(page, viewer, "cursors")
    linked(start, "Keep both pairs in order")
    linked(stop, "Keep both pairs in order")
    cleared(page.get_by_label("Symbols"), page.get_by_label("Lower Hz"))
    empty_live(selection, "Invalid cursor selection")
    stop.fill("128")
    expect(selection).to_contain_text("From sample 32 up to but not including 128")
    expect(selection).to_be_visible()
    assert selection.evaluate("node => node === window.cursorSelection")
    empty_live(alert, "Cleared cursor alert")
    cleared(start, stop)


def sweep_filters(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/sweep")
    first = page.get_by_label("First radio")
    second = page.get_by_label("Second radio")
    alert = page.locator("form.sweep-filters").get_by_role("alert", include_hidden=True)
    empty_live(alert, "Sweep filters alert")
    second.select_option("EX-A")
    apply = page.get_by_role("button", name="Apply")
    apply.click()
    shot(page, viewer, "sweep-filters")
    words = "Choose two different radios."
    expect(alert).to_have_text(words)
    linked(first, words)
    linked(second, words)
    second.select_option("EX-C")
    empty_live(alert, "Cleared Sweep filters alert")
    cleared(first, second)
    apply.click()
    applied(page, "b", "EX-C")
    expect(page.get_by_role("table", name="Signals found")).to_be_visible()


def sort_state(page: Page, viewer: Viewer) -> None:
    page.set_viewport_size({"width": 1440, "height": 900})
    visit(page, viewer, "#/sweep")
    found = page.get_by_role("table", name="Signals found")
    expect(found).to_be_visible()
    last = found.get_by_role("columnheader", name=re.compile("^Last heard"))
    assert last.get_attribute("aria-sort") == "descending", "Sweep default sort is not exposed."
    mhz = found.get_by_role("columnheader", name="MHz", exact=True)
    order = mhz.get_by_role("link", name="MHz", exact=True)
    viewer.tab_to(page, order)
    for direction, first in (("ascending", "EX pager"), ("descending", "EX mesh")):
        page.keyboard.press("Enter")
        expect(mhz).to_have_attribute("aria-sort", direction)
        expect(found.locator("th[aria-sort]")).to_have_count(1)
        expect(order).to_be_focused()
        expect(found.get_by_role("row").nth(1)).to_contain_text(first)
    shot(page, viewer, "sweep-sort")


def scenarios(page: Page, viewer: Viewer, *cases: Callable[[Page, Viewer], None]) -> None:
    # Show independent failures on the comparator, instead of masking them behind the first.
    failures = []
    for case in cases:
        try:
            case(page, viewer)
        except AssertionError as error:
            failures.append(f"{case.__name__}: {error}")
    assert not failures, "\n".join(failures)


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    fill(viewer.pg)
    scenarios(
        page,
        viewer,
        search_band,
        calls_length,
        analysis_period,
        recordings_range,
        time_dialog,
        pending_edit,
        cursors,
        sweep_filters,
    )


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    fill(viewer.pg)
    scenarios(page, viewer, mobile_zone, sort_state, failed_search_save)

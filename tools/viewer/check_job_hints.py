"""The viewer reads each job even when the hint lists neither of them."""

from datetime import UTC, datetime, timedelta

from playwright.sync_api import Page

from tools.viewer.check_player import until
from tools.viewer.run import Viewer

# Control the stream and the two status replies, not the page's event handlers or timers.
JOBS = """
window.EventSource = class extends EventTarget {
  constructor() { super(); window.stream = this; }
};
window.hint = kind => stream.dispatchEvent(new MessageEvent(kind, {data: '{"jobs":[]}'}));
window.reads = {edit: 0, file: 0};
const original = window.fetch;
const id = '00000000-0000-0000-0000-000000000001';
window.fetch = async (url, options) => {
  if (url === '/api/v1/changes/example') return Response.json({id: 'example'});
  const kind = url === '/api/v1/jobs/example' ? 'edit' :
    url === '/api/v1/exports/' + id ? 'file' : null;
  if (!kind) return original(url, options);
  const step = ++reads[kind];
  if (step === 2 || step === 4) await new Promise(resolve => { window[kind] = resolve; });
  const progress = Math.min(step, 5);
  return Response.json({state: step === 6 ? 'done' : 'running', progress, total: 5,
    written: progress, items: 5, format: 'csv', share: progress / 5, file: step === 6});
};
window.startJobs = async () => {
  await import('./actions/export.js');
  const {finish} = await import('./core/editing.js');
  window.statusBox = document.createElement('div');
  finish({job: 'example', id: 'example'}, statusBox).then(reply => { window.finished = reply; });
  dispatchEvent(new StorageEvent('storage', {key: 'airsweeper-export:' + id, newValue: '1'}));
};
"""


def exercise(page: Page, viewer: Viewer, *, keyboard: bool) -> None:
    page.add_init_script(JOBS)
    page.clock.install()
    page.goto(viewer.url + "#/home")
    page.clock.pause_at(datetime.now(UTC) + timedelta(minutes=1))
    page.evaluate("startJobs()")
    until(
        page,
        "statusBox.textContent.startsWith('1 of') && !!document.querySelector('#exports button')",
    )
    # Setup is slow. The original short fallback still works before ready.
    page.clock.fast_forward(1100)
    until(page, "!!window.edit && !!window.file")
    # Ready arrives during stale reads. Do not start parallel requests or miss the wake.
    page.evaluate("hint('ready')")
    assert page.evaluate("reads") == {"edit": 2, "file": 2}
    page.evaluate("window.edit(); window.file()")
    until(
        page,
        "statusBox.textContent.startsWith('3 of') && document.querySelector('#exports progress').value === 0.6",
    )
    page.clock.fast_forward(3000)
    assert page.evaluate("reads") == {"edit": 3, "file": 3}
    page.evaluate("hint('job')")
    until(page, "reads.edit === 4 && reads.file === 4")
    # A burst during the fourth read needs one follow-up, even with no clock advance.
    page.evaluate("hint('job'); hint('job')")
    assert page.evaluate("reads") == {"edit": 4, "file": 4}
    page.evaluate("window.edit(); window.file()")
    until(
        page,
        "statusBox.textContent.startsWith('5 of') && document.querySelector('#exports progress').value === 1",
    )
    # The completion hint is lost altogether.
    page.clock.fast_forward(31000)
    until(
        page,
        "window.finished?.jobState === 'done' && document.querySelector('#exports progress').hidden",
    )
    assert page.evaluate("finished.id") == "example"
    page.evaluate("hint('job')")
    page.clock.fast_forward(31000)
    assert page.evaluate("reads") == {"edit": 6, "file": 6}
    page.clock.resume()
    dismiss = page.get_by_role("button", name="Dismiss the export of 5 items")
    if keyboard:
        viewer.tab_to(page, dismiss)
        page.keyboard.press("Enter")
    else:
        dismiss.click()
    until(page, "!document.querySelector('#exports')")


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard=True)

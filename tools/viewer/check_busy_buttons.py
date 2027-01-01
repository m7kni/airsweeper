"""Exercise the viewer's focusable disabled button styles in a real dialog."""

from playwright.sync_api import Page, expect

from tools.viewer.check_search import land
from tools.viewer.run import Viewer


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    land(page, viewer)
    # Set the shared presentation state directly: the owning screens guard submission separately.
    page.evaluate("""async () => {
      const { edit } = await import('/core/dialog.js');
      const { button } = await import('/core/parts.js');
      const operation = button('Run operation');
      const native = button('Unavailable', null, {disabled: true});
      const dialog = edit({title: 'Example edit', body: [operation, native], onSave() {}});
      for (const control of [operation, dialog.querySelector('button[type=submit]')]) {
        control.setAttribute('aria-disabled', 'true');
      }
    }""")
    dialog = page.get_by_role("dialog", name="Example edit")
    busy = [dialog.get_by_role("button", name=name) for name in ("Run operation", "Save")]
    native = dialog.get_by_role("button", name="Unavailable")
    faults: list[str] = []
    surface = "node => { const s = getComputedStyle(node); return [s.backgroundColor, s.filter]; }"
    for control in busy:
        expect(control).to_be_disabled()
        expect(control).to_have_css(
            "opacity", native.evaluate("node => getComputedStyle(node).opacity")
        )
        expect(control).to_have_css("cursor", "default")
        if not keys:
            resting = control.evaluate(surface)
            control.hover()
            if control.evaluate(surface) != resting:
                faults.append("Busy button changed its surface on hover")
            page.mouse.move(1, 1)

    page.emulate_media(forced_colors="active")
    grey = native.evaluate("node => getComputedStyle(node).color")
    for control in busy:
        viewer.tab_to(page, control)
        expect(control).to_be_focused()
        cue = control.evaluate("""node => {
          const s = getComputedStyle(node);
          return {colour: s.color, opacity: Number(s.opacity), outline: s.outlineStyle,
            width: parseFloat(s.outlineWidth), focused: node.matches(':focus-visible')};
        }""")
        if cue["colour"] != grey:
            faults.append("Busy button does not use the disabled colour in forced colours")
        if not (
            cue["focused"]
            and cue["opacity"] == 1
            and cue["outline"] != "none"
            and cue["width"] >= 2
        ):
            faults.append("Busy button must keep its full-strength focus cue in forced colours")
    assert not faults, "\n".join(faults)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)

"""Measure the second Analysis series against its track and card in the real viewer."""

from playwright.sync_api import Page

from tools.viewer.check_analysis import begin
from tools.viewer.check_player import until
from tools.viewer.run import Viewer


def luminance(rgba: list[int]) -> float:
    """WCAG 2.2 relative luminance of an opaque sRGB colour."""
    *rgb, alpha = rgba
    assert alpha == 255, f"expected a solid chart colour, got {rgba}"
    result = 0.0
    for channel, weight in zip(rgb, (0.2126, 0.7152, 0.0722), strict=True):
        value = channel / 255
        linear = value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        result += weight * linear
    return result


def contrast(a: float, b: float) -> float:
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def check(page: Page, viewer: Viewer) -> None:
    begin(page, viewer, single=False)
    selector = '[aria-label="Second: Hour"] .activity[aria-label^="19:00 BST,"] .track > span'
    until(
        page,
        """selector => {
          const fill = document.querySelector(selector);
          return fill && fill.offsetWidth > 0 && fill.offsetWidth < fill.parentElement.offsetWidth;
        }""",
        arg=selector,
    )
    colours = page.locator(selector).evaluate("""fill => {
      const paint = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
      return [fill, fill.parentElement, fill.closest('section')].map(node => {
        paint.clearRect(0, 0, 1, 1);
        paint.fillStyle = getComputedStyle(node).backgroundColor;
        paint.fillRect(0, 0, 1, 1);
        return Array.from(paint.getImageData(0, 0, 1, 1).data);
      });
    }""")
    bar, track, card = map(luminance, colours)
    against_track, against_card = contrast(bar, track), contrast(bar, card)
    measured = (
        f"{viewer.theme} second-series bar: {against_track:.2f}:1 track, {against_card:.2f}:1 card"
    )
    print(measured, flush=True)
    assert min(against_track, against_card) >= 3, f"{measured}; need 3:1 against both"


keyboard = check  # Loading the chart directly needs no pointer.

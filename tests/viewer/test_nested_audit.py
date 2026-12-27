"""The runner is loaded twice: as the entry point and by checks that open another profile."""

import runpy
import sys
from unittest.mock import Mock

import pytest


def test_nested_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Playwright is optional. Stand in for its browser, not the runner or its checks.
    monkeypatch.setitem(sys.modules, "playwright.sync_api", Mock())
    outer = runpy.run_path("tools/viewer/run.py")
    nested = runpy.run_path("tools/viewer/run.py")
    browser = Mock()
    browser.browser_type.name = "chromium"
    first, second, later = Mock(), Mock(), Mock()
    contexts = [Mock(browser=browser) for _ in range(3)]
    for context, page in zip(contexts, (first, second, later), strict=True):
        context.new_page.return_value = page
        page.evaluate.return_value = []  # no violations
    browser.new_context.side_effect = contexts
    viewer = outer["Viewer"]("http://example.invalid/", "light", None)

    def inner(*_) -> None:
        nested["_run"](lambda *_: None, "check", browser, viewer, None)

    outer["_run"](inner, "check", browser, viewer, None, axe="audit source")
    inner()
    first.evaluate.assert_any_call("audit source")
    second.evaluate.assert_any_call("audit source")
    later.evaluate.assert_not_called()

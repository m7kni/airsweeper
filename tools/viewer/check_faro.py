"""Drive the opt-in boundary on the viewer. Only the SDK is a local stand-in."""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tools.viewer.check_player import until
from tools.viewer.run import Viewer


def open_viewer(page: Page, viewer: Viewer) -> None:
    requests: list[str] = []
    page.on("request", lambda request: requests.append(request.url))
    response = page.goto(viewer.url + "#/home")
    assert response is not None
    assert response.headers["content-security-policy"] == (
        "default-src 'self'; img-src 'self' data:; style-src 'self';"
        " frame-ancestors 'none'; base-uri 'none'; form-action 'none'; media-src 'self' blob:"
    )
    # The sidebar can appear before the router has a current address.
    until(page, "document.querySelector('#view h1')?.textContent === 'Home'")
    expect(page.get_by_role("link", name="Catalogue", exact=True)).to_be_visible()
    assert all(request.startswith(viewer.url) for request in requests)
    assert not any("faro" in request.lower() for request in requests)
    page.evaluate("""async () => {
      const { startFaro } = await import('/core/faro.js');
      const { address } = await import('/core/router.js');
      window.currentAddress = address;
      window.views = [];
      window.loaded = [];
      window.start = (settings, factory) => startFaro(settings, {
        version: '1.2.3', screens: ['home', 'catalogue'],
        load(options) {
          loaded.push(options);
          return factory ? factory() : Promise.resolve({ api: { setView(v) { views.push(v); } } });
        },
      });
    }""")


def check(page: Page, viewer: Viewer) -> None:
    open_viewer(page, viewer)
    page.evaluate("""() => {
      const url = location.origin + '/collect';
      for (const settings of [undefined, {}, {url: ''}, {url: '/collect'}, {url: 'file:///data'},
          {url: 'https://['}, {url: url.replace('://', '://example@')}, {url: url + '#fragment'},
          {url: url.replace('://', ':///')}, {url: url + ' broken'},
          {url, samplingRate: 0}, {url, samplingRate: 2}, {url, replay: true, replaySamplingRate: -1}]) {
        start(settings)(currentAddress());
      }
    }""")
    assert page.evaluate("loaded") == []
    page.evaluate("""() => {
      const url = location.origin + '/collect';
      window.changed = start({url, name: 'test', environment: 'demo', samplingRate: 0.4,
        replay: true, replaySamplingRate: 0.2, fullText: 'false', tracing: 'false'});
      changed(currentAddress());
    }""")
    until(page, "views.length > 0")
    [options] = page.evaluate("loaded")
    assert options["url"] == viewer.url + "collect"
    assert options["app"] == {"name": "test", "environment": "demo", "version": "1.2.3"}
    assert options["sessionTracking"] == {"samplingRate": 0.4}
    assert options["tracing"] is False
    assert options["replay"] == {
        "samplingRate": 0.2,
        "maskTextSelector": "*",
        "maskAllInputs": True,
        "maskInputOptions": {"password": True},
    }
    page.get_by_role("link", name="Catalogue", exact=True).click()
    until(page, "currentAddress()?.screen === 'catalogue'")
    page.evaluate("""async () => {
      const { parse } = await import('/core/address.js');
      changed(currentAddress());
      changed(parse('#/catalogue?q=marked&item=marked'));
      changed(parse('#/marked?item=marked'));
    }""")
    assert page.evaluate("views") == [{"name": n} for n in ("home", "catalogue", "not-found")]


def keyboard(page: Page, viewer: Viewer) -> None:
    open_viewer(page, viewer)
    page.evaluate("""() => {
      const url = location.origin + '/collect';
      window.broken = start({url}, () => ({api: {setView() { throw new Error('offline'); }}}));
      broken(currentAddress());
      start({url}, () => Promise.reject(new Error('offline')))(currentAddress());
      start({url, tracing: true}, () => new Promise(() => {}))(currentAddress());
      window.changed = start({url, replay: true, fullText: true},
        () => new Promise(resolve => { window.ready = resolve; }));
      changed(currentAddress());
    }""")
    viewer.tab_to(page, page.get_by_role("link", name="Catalogue", exact=True))
    page.keyboard.press("Enter")
    until(page, "currentAddress()?.screen === 'catalogue'")
    page.evaluate("""() => {
      broken(currentAddress());
      changed(currentAddress());
      ready({api: {setView(v) { views.push(v); }}});
    }""")
    until(page, "views.length > 0")
    assert page.evaluate("views") == [{"name": "catalogue"}]
    plain, rejected, tracing, full = page.evaluate("loaded")
    assert rejected == plain
    assert plain["tracing"] is plain["replay"] is False
    assert tracing["tracing"] == {"propagateTraceHeaderCorsUrls": []}
    assert tracing["replay"] is False
    assert full["tracing"] is False
    assert full["replay"]["maskTextSelector"] is None
    assert full["replay"]["maskAllInputs"] is False
    assert full["replay"]["maskInputOptions"] == {"password": True}

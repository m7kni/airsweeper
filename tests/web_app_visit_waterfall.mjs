// Run via the Python fixture in Node, or load instead of app.js on its loopback page.
const node = typeof document === "undefined";
const timer = globalThis.setTimeout;
const drawing = new WeakMap();
function trace(canvas, method, args) {
  if (!drawing.has(canvas)) drawing.set(canvas, {});
  drawing.get(canvas)[method] = args;
}

const events = new EventTarget();
if (node) {
  class Element extends EventTarget {
    children = [];
    attributes = new Map();
    style = {};
    clientWidth = 800;
    open = false;
    value = "";
    constructor(tag) { super(); this.tagName = tag.toUpperCase(); }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    get textContent() { return this.children.map((c) => c instanceof Element ? c.textContent : c).join(""); }
    set textContent(text) { this.children = [text]; }
    setAttribute(key, value) { this.attributes.set(key, String(value)); }
    getAttribute(key) { return this.attributes.get(key); }
    querySelector(selector) { return find(this, selector.toUpperCase()); }
    focus() { document.activeElement = this; }
    click() { this.dispatchEvent(new Event("click")); }
    getContext() { return new Proxy({}, { get: (_, method) => (...args) => trace(this, method, args) }); }
  }
  const ids = { view: new Element("main"), state: new Element("p"), notice: new Element("p") };
  Object.assign(globalThis, {
    document: { createElement: (tag) => new Element(tag), getElementById: (id) => ids[id], querySelectorAll: () => [] },
    window: globalThis, location: { hash: "#/signal/1" }, scrollTo: () => {},
    addEventListener: events.addEventListener.bind(events), matchMedia: () => new EventTarget(),
    getComputedStyle: () => ({ getPropertyValue: () => "" }),
    ImageData: class { constructor(w, h) { this.data = new Uint8ClampedArray(w * h * 4); } },
    OffscreenCanvas: class { getContext() { return { putImageData() {} }; } },
    setTimeout: (...args) => timer(...args).unref(),
  });
} else {
  for (const method of ["drawImage", "fillRect"]) {
    const original = CanvasRenderingContext2D.prototype[method];
    CanvasRenderingContext2D.prototype[method] = function (...args) {
      trace(this.canvas, method, args);
      return original.apply(this, args);
    };
  }
  history.replaceState(null, "", "#/signal/1");
}

const fixture = node ? JSON.parse((await import("node:fs")).readFileSync(0, "utf8")) : null;
const load = globalThis.fetch.bind(globalThis);
const requests = [];
globalThis.fetch = async (path) => {
  const [endpoint, query] = path.split("?");
  const key = endpoint.slice("api/".length);
  const reply = fixture ? Promise.resolve(Response.json(fixture[key])) : load(path);
  if (!key.startsWith("waterfall/")) return reply;
  // Start each request now, but release its genuine response in the chosen order.
  return new Promise((resolve) => requests.push({ key, query: new URLSearchParams(query), reply, resolve }));
};

const check = (condition, message) => { if (!condition) throw new Error(message); };
const tick = (ms = 0) => new Promise((resolve) => timer(resolve, ms));
async function until(condition, message) {
  for (let n = 0; n < 200; n++) {
    if (condition()) return;
    await tick(10);
  }
  check(false, message);
}
const descendants = (root) => Array.from(root.children).filter((c) => c.tagName)
  .flatMap((c) => [c, ...descendants(c)]);
const find = (root, tag, predicate = () => true) => descendants(root).find((c) => c.tagName === tag && predicate(c));
const view = document.getElementById("view");
const canvas = () => find(view, "CANVAS");
const action = (visit) => find(visit, "BUTTON", (b) => b.textContent.includes("Show waterfall"));
const includes = (element, text) => element?.textContent.includes(text);
const visits = {
  strong: { id: 1, name: "strong-visit", time: "2000-01-01 12:00:00 UTC", edges: [199998800, 200001200], crop: [199986800, 200013200] },
  weak: { id: 2, name: "weak-visit", time: "2000-01-02 12:00:00 UTC", edges: [199999200, 200002600], crop: [199987200, 200014600] },
};

async function receive(index, visit, error) {
  await until(() => requests[index], `No waterfall request for ${visit.name}`);
  const { key, query, reply, resolve } = requests[index];
  check(key === `waterfall/${visit.id}`, `Wrong recording requested for ${visit.name}: ${key}`);
  check(["low", "high"].every((k, edge) => Number(query.get(k)) === visit.crop[edge]), `Wrong frequency crop for ${visit.name}`);
  const response = await reply;
  check(response.ok, `Fixture waterfall returned ${response.status}`);
  const data = await response.json();
  resolve(error ? Response.json({ error }, { status: 404 }) : Response.json(data));
  await tick();
  return data;
}

function marked(plot, data, visit) {
  const { drawImage: [, left, top, width], fillRect: [x, y, markWidth] } = drawing.get(plot);
  const hz = (px) => data.low + (px - left) * (data.high - data.low) / width;
  check(y < top && Math.abs(hz(x) - visit.edges[0]) < 1 && Math.abs(hz(x + markWidth) - visit.edges[1]) < 1,
    `Waterfall did not bracket the edges of ${visit.name}`);
}

async function exercise() {
  await import(node ? "../src/airsweeper/web/static/app.js" : "./app.js");
  const { strong, weak } = visits;
  const first = await receive(0, strong);
  await until(canvas, "The strongest visit did not open by default");
  check(requests.length === 1, "The signal page prefetched a second waterfall");
  const [weakDetails, strongDetails] = descendants(view).filter((c) => c.tagName === "DETAILS");
  check(strongDetails.open && !weakDetails.open, "The strongest visit must be expanded by default");
  check(includes(strongDetails, "test-1") && includes(weakDetails, "test-2"), "Missing radio on a visit");
  for (const fact of ["128", "2.500%", "probe", "reader: failed"]) {
    check(includes(weakDetails, fact) && !includes(strongDetails, fact), `Wrong visit for capture problem: ${fact}`);
  }
  if (node) weakDetails.open = true;
  else find(weakDetails, "SUMMARY").click();
  const weaker = action(weakDetails), stronger = action(strongDetails);
  check(weaker, "The weaker visit has no waterfall action");
  check(stronger, "The strongest visit has no waterfall action");
  const chart = find(view, "SECTION", (section) => descendants(section).includes(canvas()));
  const label = find(chart, "P", (p) => p.getAttribute("role") === "status");
  check(label, "The selected visit and its load state need a live status");
  const selected = (button, visit) => {
    check(button.getAttribute("aria-pressed") === "true" && includes(label, visit.name) && includes(label, visit.time),
      `The chart does not identify the selected ${visit.name} and its UTC time`);
  };
  selected(stronger, strong);
  marked(canvas(), first, strong);
  const neighbour = (hz) => find(view, "TR", (row) => includes(row, hz));
  check(includes(neighbour("200.0400"), "disputed") && !includes(neighbour("200.0200"), "disputed"),
    "The dispute must follow the right nearby signal");

  const from = find(weakDetails, "INPUT");
  from.value = "0.25";
  weaker.focus();
  weaker.click();
  check(!canvas(), "The old plot remained visible under the newly selected visit");
  const second = await receive(1, weak);
  await until(canvas, "The weaker visit did not render a waterfall");
  selected(weaker, weak);
  check(stronger.getAttribute("aria-pressed") === "false", "Two visits are marked as selected");
  marked(canvas(), second, weak);
  check(includes(chart, "1.00 s") && includes(chart, "missing"), "Missing sample gap on the weak visit");
  check(from === find(weakDetails, "INPUT") && from.value === "0.25" && document.activeElement === weaker,
    "Switching the chart reset the download interval or moved focus");

  stronger.click();
  check(!includes(chart, "1.00 s"), "The previous visit's gap survived the switch");
  weaker.click();
  const latest = await receive(3, weak);
  await until(canvas, "The latest response did not show while an older request was pending");
  const current = canvas();
  await receive(2, strong);
  selected(weaker, weak);
  check(canvas() === current, "A late success replaced the current waterfall");
  marked(current, latest, weak);

  const missing = "This recording has not been prepared yet";
  stronger.click();
  await receive(4, strong, missing);
  await until(() => includes(label, missing), "Missing waterfall was not reported for the selected visit");
  selected(stronger, strong);
  check(!canvas(), "A failed visit displayed another visit's plot");
  weaker.click();
  const recovered = await receive(5, weak);
  await until(canvas, "A different visit could not be inspected after a missing waterfall");
  selected(weaker, weak);
  marked(canvas(), recovered, weak);

  stronger.click();
  weaker.click();
  await receive(7, weak);
  await until(canvas, "The latest waterfall did not render");
  const recoveredCanvas = canvas();
  await receive(6, strong, missing);
  selected(weaker, weak);
  check(canvas() === recoveredCanvas && !includes(label, missing), "A stale error hid the current waterfall");

  stronger.click();
  const beforeLeaving = label.textContent;
  location.hash = "#/recordings";
  if (node) events.dispatchEvent(new Event("hashchange"));
  const heading = () => find(view, "H1");
  await until(() => includes(heading(), "Recordings"), "The recordings page did not open");
  await receive(8, strong);
  check(!find(chart, "CANVAS") && label.textContent === beforeLeaving, "A late response changed the departed signal page");
  check(document.activeElement === heading(), "Navigation did not focus the current route heading");

  location.hash = "#/signal/1";
  if (node) events.dispatchEvent(new Event("hashchange"));
  await until(() => requests[9], "No default waterfall requested on return to the signal");
  await until(() => document.activeElement === heading(), "Signal route focus waited for its waterfall response");
  await receive(9, strong);
  await until(canvas, "The default waterfall did not render when returning to the signal");
  const field = (name) => find(find(view, "LABEL", (l) => includes(l, name)), "INPUT");
  const apply = find(view, "BUTTON", (b) => includes(b, "Apply range"));
  check(apply, "No keyboard route to apply a waterfall range");
  field("From (MHz)").value = "199.999";
  field("To (MHz)").value = "200.001";
  apply.click();
  await receive(10, { ...strong, crop: [199999000, 200001000] });
}

try {
  await exercise();
  if (!node) document.body.append(Object.assign(document.createElement("pre"), { id: "web-check", textContent: "PASS" }));
  console.log("Visit waterfall selection, edges, errors, race and navigation passed");
} catch (error) {
  if (!node) document.body.append(Object.assign(document.createElement("pre"), { id: "web-check", textContent: `FAIL: ${error.message}` }));
  throw error;
}

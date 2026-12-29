// Shows the screen that the address names, and brings it back as it was on Back.
//
// A screen is a file in screens/ whose default export has:
//   title               the heading and the page title
//   render(view, ctx)   fill the element. Without it the page says "Not built yet"
//   resume(view, ctx)   optional. Runs when Back shows the same element again
//   leave(view)         optional. Runs when another screen opens. Stop timers and sound here
//   styles              true if screens/<name>.css exists
//
// ctx has the parsed address (screen, filters, tab, sort, item), address (all of those together),
// signal (aborted when this view is thrown away), go(link, {replace}), reload(), and
// head(sub, right), which returns the elements at the top of the screen. A result list can save
// its place with remember(place) and register a final measurement with onDeparture(measure).
import { change, link, parse } from "./address.js";
import { closeDialogs } from "./dialog.js";
import { $, h, styles } from "./dom.js";
import { redraw } from "./focus.js";
import { message } from "./states.js";

const KEEP = 20; // how many views Back can restore
const kept = new Map(); // {id, hash, address, view, screen, ctx, stop, y, focus} by id
let current = null;
let options;
let serial = 0;
const loaded = new Map(); // the screens that are here already, by name

export const address = () => current.address;
export const isOpen = (key) => current.address.item?.key === key;

/** Record controls already applied by this screen without rebuilding it or losing focus. */
export function rememberFilters(ctx, filters) {
  if (ctx !== current.ctx || ctx.signal.aborted) return;
  const hash = link(ctx.screen, { ...current.address, filters });
  if (current.hash === hash) return;
  history.replaceState(history.state, "", hash);
  current.hash = hash;
  current.address.filters = ctx.filters = parse(hash).filters;
}

const fresh = () => `${Date.now()}-${++serial}`; // randomUUID needs https

/** Open a link. replace: change this entry instead of adding one for Back. */
export function go(href, { replace = false } = {}) {
  if (!replace) current.savePlace?.();
  if (replace) history.replaceState(history.state, "", href);
  else if (href === current.hash) {
    render(current);
    return;
  } else history.pushState({ id: fresh() }, "", href);
  arrive();
}

/** Open an item beside this screen, or close it with undefined. Back still leads to the screen before. */
export const openItem = (item) => go(link(current.address.screen, change(current.address, { item })), { replace: true });

/** Draw this screen again and forget the kept ones, such as after a change of time zone. */
export function reset() {
  if (!current) return; // the time zone can change while the first screen is still loading
  for (const entry of kept.values()) if (entry !== current) drop(entry);
  current.savePlace?.();
  render(current);
  options.changed(current.address, { again: true });
}

function drop(entry) {
  kept.delete(entry.id);
  entry.stop?.abort();
}

/** The history moved, or go() moved it. */
function arrive() {
  const hash = location.hash || link("home");
  let id = history.state?.id;
  if (id && id === current?.id && hash === current.hash) return;
  // A native traversal can leave a final snapshot on the departing entry.
  // Fold it into the usual state on return. replaceState clears that snapshot.
  const saved = window.navigation?.currentEntry?.getState();
  if (id && saved?.id === id) history.replaceState(saved, "");
  if (!id) {
    // A plain link was followed. It may lead to where we already are.
    id = hash === current?.hash ? current.id : fresh();
    history.replaceState({ id }, "", hash);
    if (id === current?.id) return;
  }
  if (id === current?.id) replaced(hash);
  else opened(id, hash);
}

function read(hash) {
  try {
    return parse(hash);
  } catch (error) {
    console.error(error);
    return { screen: "", filters: {}, unreadable: true };
  }
}

function replaced(hash) {
  const before = link(current.address.screen, { ...current.address, item: undefined });
  const address = read(hash);
  Object.assign(current, { hash, address });
  const same = before === link(address.screen, { ...address, item: undefined });
  options.changed(address, { opened: same });
  if (same && current.ctx) Object.assign(current.ctx, address, { address });
  if (same) return;
  // A detail shares its list's place. A different filter starts a new list.
  history.replaceState({ id: current.id }, "");
  closeDialogs();
  render(current);
}

function opened(id, hash) {
  const first = !current;
  closeDialogs();
  if (current) {
    current.y = scrollY;
    current.screen?.leave?.(current.view);
  }
  const old = kept.get(id);
  const back = old?.hash === hash;
  if (old && !back) drop(old);
  current = back ? old : { id, hash, address: read(hash), view: h("div") };
  kept.delete(id);
  kept.set(id, current); // the newest is last
  if (kept.size > KEEP) drop(kept.values().next().value);
  const { view, focus, y } = current;
  $("#view").replaceChildren(view);
  options.changed(current.address);
  if (!back) {
    render(current, !first);
    return;
  }
  title();
  (focus?.isConnected ? focus : $("h1", view))?.focus({ preventScroll: true });
  scrollTo(0, y);
  current.screen?.resume?.(view, current.ctx);
}

const title = () => (document.title = `${current.screen?.title || "Not found"} - airsweeper`);

async function load(name) {
  const screen = (await import(`../screens/${name}.js`)).default;
  if (screen.styles) await styles(`screens/${name}.css`);
  loaded.set(name, screen);
}

function fill(view, screen, ctx) {
  if (screen?.render) screen.render(view, ctx);
  else if (screen) view.append(...ctx.head(), h("p", { class: "quiet" }, "Not built yet."));
  else {
    const words = { title: "There is no such page", text: "Check the address, or choose a page from the menu." };
    view.append(...ctx.head(), message("empty", words));
  }
}

/** Draw a view. If its screen is here, that is done before this returns. Else the controls of the view
 *  before would stay on the page for a moment, and what the reader does with them would be lost. */
async function render(entry, arrived = false) {
  entry.stop?.abort();
  entry.stop = new AbortController();
  const { signal } = entry.stop;
  const { view } = entry;
  const name = entry.address.screen;
  let failed;
  entry.screen = null;
  if (options.screens.includes(name) && !loaded.has(name)) {
    try {
      await load(name);
    } catch (error) {
      failed = error;
    }
    if (signal.aborted) return;
  }
  entry.screen = loaded.get(name);
  const at = entry.address;
  if (at.unreadable) failed = new Error("the address cannot be read");
  const advice = at.unreadable ? "This address cannot be read. Check it, or choose a page from the menu." : "This page did not load. Reload it to try again.";
  const head = (sub, right) => options.head(at, entry.screen?.title || "Not found", sub, right);
  const remember = (place, navigating = false) => {
    if (entry === current && !signal.aborted && history.state?.id === entry.id) {
      const state = { id: entry.id, place };
      // replaceState during a native navigation would cancel it.
      if (navigating) navigation.updateCurrentEntry({ state });
      else history.replaceState(state, "");
    }
  };
  const place = entry === current && history.state?.place;
  entry.savePlace = null;
  const onDeparture = (measure) => {
    entry.savePlace = (navigating) => {
      const latest = measure(entry.focus);
      if (latest) remember(latest, navigating);
    };
  };
  const reload = () => {
    entry.savePlace?.();
    render(entry);
  };
  entry.ctx = { ...at, address: at, signal, go, head, place, remember, onDeparture, reload };
  redraw(() => {
    view.replaceChildren();
    try {
      if (failed) throw failed;
      fill(view, entry.screen, entry.ctx);
    } catch (error) {
      console.error(error);
      view.replaceChildren(...head(), message("error", { text: advice }));
    }
  });
  if (entry !== current) return;
  title();
  if (arrived) {
    scrollTo(0, 0);
    $("h1", view)?.focus({ preventScroll: true });
  }
}

/**
 * screens: the names that exist. head(address, title, sub, right) returns the top of a screen.
 * changed(address, {opened, again}) runs when the address changes, for the menu and the panel.
 * opened: the owner opened or closed an item just now. again: draw everything again.
 */
export function startRouter(given) {
  options = given;
  history.scrollRestoration = "manual";
  $("#view").addEventListener("focusin", (event) => (current.focus = event.target));
  // Native Back, Forward and fragment links move history before popstate.
  // Save while the departing entry still owns it, without intercepting the move.
  if (window.navigation) {
    navigation.addEventListener("navigate", (event) => {
      if (event.navigationType === "traverse" || event.hashChange) current.savePlace?.(true);
    });
  } else {
    addEventListener("click", (event) => {
      if (!event.defaultPrevented && event.target.closest?.('a[href^="#"]')) current.savePlace?.();
    });
  }
  addEventListener("popstate", arrive);
  addEventListener("hashchange", arrive);
  arrive();
}

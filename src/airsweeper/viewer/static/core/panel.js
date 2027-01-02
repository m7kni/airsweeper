// The details of the open item, beside the screen.
//
// Each section is one file in panel/, whose default export is null until it is built, or has:
//   render(item, ctx)  returns an element, null for nothing, or a promise of either
//   title              optional heading
//   fold               true to start closed, under its title
//
// item is {key, rec}. ctx has signal, load(path, filters), which asks the server only once for each
// item however many sections need the same reply, and head({icon, dashed, type, title, buttons}).
import { actionButtons } from "./actions.js";
import { get } from "./api.js";
import { $, $$, h, styles } from "./dom.js";
import { mark, redraw, restore } from "./focus.js";
import { icon } from "./icons.js";
import { button } from "./parts.js";
import { address, openItem } from "./router.js";
import { holdsResult, openResult, resultAddress } from "./rows.js";
import { keep, settings } from "./settings.js";
import faint, { isFaint } from "../panel/faint.js";

const unfolded = new Set();
let sections = [];
let shown;
let stop;
let from;
let conversation;
let rail;
let compactRail;
let watchList;
const errors = globalThis.document && h("div", { id: "panel-errors", class: "sr", role: "alert" });
if (errors) document.body.append(errors);

/** list holds [name, section], in the order to show them. */
export const setSections = (list) => (sections = list.filter(([, section]) => section));

export function closePanel() {
  if (shown) openItem(undefined);
}

/** Only the player's title asks to jump to a turn, even when this panel is already open. */
export async function openCall(item) {
  openItem(item);
  const focus = document.activeElement;
  const body = await conversation;
  if (!body?.isConnected || focus !== document.activeElement) return;
  const turn = $("[data-call][aria-current]", body);
  if (!turn) return;
  const copies = turn.closest("details");
  if (copies) copies.open = true;
  $(".line button", turn).focus({ preventScroll: true });
  turn.scrollIntoView({ block: "center" });
}

function wrap(name, { title, fold }, body) {
  const id = `panel-${name}`;
  if (!fold) return h("section", { id }, title && h("h3", {}, title), body);
  const toggle = (event) => unfolded[event.target.open ? "add" : "delete"](name);
  return h("details", { id, open: unfolded.has(name), on: { toggle } }, h("summary", {}, title), body);
}

function place([name, section], item, ctx) {
  const box = h("div");
  const fill = async () => {
    let body;
    try {
      body = await section.render(item, ctx);
    } catch (error) {
      const known = error.retry !== undefined;
      if (!known && !ctx.signal.aborted) console.error(error);
      const message = known ? error.message : "This part did not load.";
      if (!ctx.signal.aborted) ctx.announceError(message);
      body = h("p", { class: "problem" }, message);
    }
    if (body && !ctx.signal.aborted) redraw(() => box.replaceChildren(wrap(name, section, body)));
    return body;
  };
  const ready = fill();
  if (name === "conversation") conversation = ready;
  return box;
}

const results = () => $$("#view [data-open]").flatMap((control) => {
  const row = control.closest("[data-key]");
  return row ? { row, control, target: resultAddress(control) } : [];
});

function resultFor(list, item) {
  if (!item) return;
  // A direct row is more precise than a group containing that address.
  return list.find(({ target }) => target.key === item.key && (!item.rec || target.rec === item.rec))
    || list.find(({ row, control }) => holdsResult(row, item, control));
}

const placeOf = ({ target: { key, rec } }) => `${key} ${rec ?? ""}`;

function neighbours() {
  const list = results().filter(({ row }) => !row.closest("[hidden]"));
  const current = resultFor(list, shown);
  if (!current) return [];
  // Different meaning passages can open the same hearing. Visit each detail address once.
  const distinct = [...Map.groupBy(list, placeOf).values()].map(([first]) => first);
  const at = distinct.findIndex((one) => placeOf(one) === placeOf(current));
  return [distinct[at - 1]?.control, distinct[at + 1]?.control];
}

function syncList() {
  const nextRail = shown && compactRail.matches && $("#view .split > details.filters");
  if (nextRail !== rail) {
    if (rail) {
      delete rail.dataset.detailFilter;
      rail.open = !drawerOverlay.matches || rail.contains(document.activeElement);
    }
    rail = nextRail;
    if (rail) {
      rail.dataset.detailFilter = "";
      rail.open = rail.contains(document.activeElement) && document.activeElement !== $("summary", rail);
    }
  }
  if (!shown) return;
  const [previous, next] = neighbours();
  $("#panel-prev")?.setAttribute("aria-disabled", String(!previous));
  $("#panel-next")?.setAttribute("aria-disabled", String(!next));
}

function step(i) {
  const control = neighbours()[i];
  if (!control) return;
  openResult(control);
  $(i ? "#panel-next" : "#panel-prev").focus({ preventScroll: true });
}

const MIN = 310;
const maximum = () => Math.max(MIN, Math.min(640, Math.floor(innerWidth * 0.44)));
const clamp = (width) => Math.min(maximum(), Math.max(MIN, width));
const preferred = () => Number.isFinite(settings.panelWidth) ? settings.panelWidth : 410;

function resizer(signal) {
  const grip = h("div", { class: "panel-resize", role: "separator", tabindex: "0", id: "panel-resize",
    "aria-orientation": "vertical", "aria-label": "Resize details", "aria-controls": "panel", "aria-valuemin": MIN });
  let drag;
  const draw = (width) => {
    grip.setAttribute("aria-valuemax", maximum());
    grip.setAttribute("aria-valuenow", clamp(width));
    document.body.style.setProperty("--detail-width", `${width}px`);
  };
  const save = (width) => {
    keep({ panelWidth: width });
    draw(width);
  };
  const width = () => Math.round($("#panel").getBoundingClientRect().width);
  grip.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || !event.isPrimary) return;
    grip.setPointerCapture(event.pointerId);
    drag = { id: event.pointerId, x: event.clientX, width: width() };
  });
  const at = (event) => clamp(Math.round(drag.width + drag.x - event.clientX));
  grip.addEventListener("pointermove", (event) => { if (drag?.id === event.pointerId) draw(at(event)); });
  grip.addEventListener("pointerup", (event) => {
    if (drag?.id !== event.pointerId) return;
    save(at(event));
    drag = undefined;
  });
  grip.addEventListener("lostpointercapture", () => {
    if (drag) draw(preferred());
    drag = undefined;
  });
  grip.addEventListener("keydown", (event) => {
    const next = { ArrowLeft: width() + 20, ArrowRight: width() - 20, Home: MIN, End: maximum() }[event.key];
    if (next === undefined || event.altKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    save(clamp(next));
  });
  addEventListener("resize", () => draw(preferred()), { signal });
  draw(preferred());
  return grip;
}

function draw(item) {
  const { signal } = stop;
  const replies = new Map();
  const said = new Set(); // Several sections can share the same failed request.
  const pending = [];
  const announceError = (message) => {
    if (said.has(message)) return;
    said.add(message);
    pending.push(message);
    if (pending.length === 1) queueMicrotask(() => {
      if (!signal.aborted) errors.textContent = `Details: ${pending.join(" ")}`;
      pending.length = 0;
    });
  };
  const load = (path, filters) => {
    const key = JSON.stringify([path, filters]);
    if (!replies.has(key)) replies.set(key, get(path, filters, signal));
    return replies.get(key);
  };
  const close = button("", closePanel, { cls: "icon", icon: "x", aria: "Close details" });
  const placeholder = h("span", { class: "p-type" });
  const previous = button("", () => step(0), { cls: "icon", icon: "prev", aria: "Previous item", id: "panel-prev", tip: "Previous item" });
  const next = button("", () => step(1), { cls: "icon", icon: "next", aria: "Next item", id: "panel-next", tip: "Next item" });
  const top = h("div", { class: "p-top" }, placeholder, close);
  const heading = h("h2", { tabindex: "-1" }, "Details");
  const titleRow = h("div", { class: "panel-title" }, heading,
    h("div", { class: "panel-nav", role: "group", "aria-label": "Item navigation" }, previous, next));
  const head = ({ icon: picture, dashed, type, title, buttons = [] }) => {
    const mine = h("span", { class: dashed ? "fi dashed" : "fi" }, icon(picture));
    // Leave Close connected: it may already have keyboard focus when the reply arrives.
    placeholder.replaceWith(mine, h("span", { class: "p-type" }, type), ...buttons);
    heading.textContent = title;
  };
  if (isFaint(item)) {
    // Faint bursts use the same drawer, focus and neighbour navigation, but no item actions.
    $("#panel").replaceChildren(resizer(signal), top, titleRow,
      place(["faint", faint], item, { signal, load, head, announceError }));
    return;
  }
  const target = { items: [item], count: 1, address: address(), playable: false, clipAvailable: false };
  const primary = h("div", { class: "acts" });
  const extras = h("div", { class: "acts" });
  const more = h("details", { class: "panel-more" }, h("summary", { class: "btn small", "data-name": "More actions" }, "More actions"), extras);
  const actions = h("div", { class: "acts panel-actions" }, primary, more);
  const update = () => redraw(() => {
    const buttons = actionButtons(target);
    const main = (one) => ["queue", "tag"].includes(one.dataset.name);
    primary.replaceChildren(...buttons.filter(main));
    extras.replaceChildren(...buttons.filter((one) => !main(one)), ...links);
  });
  let links = [];
  const canQueue = () => { target.playable = true; update(); };
  const canMeasure = (available) => { target.clipAvailable = available; update(); };
  const moreActions = (...buttons) => { links = buttons; update(); };
  update();
  $("#panel").replaceChildren(resizer(signal), top, titleRow, actions);
  if (sections.length) $("#panel").append(...sections.map((section) => place(section, item, { signal, load, head, canQueue, canMeasure, moreActions, announceError })));
  else $("#panel").append(h("p", { class: "quiet" }, "Not built yet."));
}

export let drawerOverlay;
let detailsOverlay;

/** Start breakpoint tracking once, when the browser shell is ready. */
export function startOverlays() {
  if (drawerOverlay) return;
  // Match core/style.css. A partial Details panel leaves the list usable.
  drawerOverlay = matchMedia("(max-width: 900px)");
  detailsOverlay = matchMedia("(max-width: 640px)");
  compactRail = matchMedia("(900px < width < 1440px)");
  compactRail.addEventListener("change", () => requestAnimationFrame(() => {
    // Calls and Search first restore their normal rail as they leave the mobile breakpoint.
    // Fold the popover after those breakpoint events, unless its controls are already in use.
    syncList();
    if (rail && !rail.contains(document.activeElement)) rail.open = false;
  }));
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented || event.isComposing || !rail?.open || !rail.contains(event.target)) return;
    event.preventDefault();
    rail.open = false;
    $("summary", rail).focus({ preventScroll: true });
  });
  styles("panel/item.css");
  watchList = new MutationObserver(syncList);
  detailsOverlay.addEventListener("change", () => {
    const box = $("#panel");
    const covered = document.activeElement?.closest("#main, #skip");
    syncOverlays();
    if (covered && detailsOverlay.matches && !box.hidden) focusDetails(box);
  });
}

/** Apply both layers' coverage whenever the drawer, Details or their layout changes. */
export function syncOverlays() {
  const panel = $("#panel");
  const drawer = drawerOverlay.matches && document.body.classList.contains("menu-open");
  const covered = drawer || (detailsOverlay.matches && !panel.hidden);
  $("#main").inert = $("#skip").inert = covered;
  panel.inert = $("#player").inert = $("#bottom").inert = drawer;
}

const focusDetails = (box) => {
  if (!box.inert && !$("dialog[open]")) $("h2", box).focus({ preventScroll: true });
};

/** Follow the address. opened: the owner did this just now, so the focus moves too. */
export function showPanel({ item }, { opened, again } = {}) {
  const box = $("#panel");
  const list = results();
  for (const { row, control } of list) row.classList.toggle("open", holdsResult(row, item, control));
  const before = shown;
  const same = item?.key === before?.key && item?.rec === before?.rec;
  if (same && !again) {
    syncList();
    return;
  }
  shown = item;
  watchList.disconnect();
  if (item) watchList.observe($("#view"), { childList: true, subtree: true });
  stop?.abort();
  if (errors.textContent) errors.textContent = "";
  stop = new AbortController();
  box.hidden = !item;
  if (item) {
    if (!same && !opened) from = null;
    else if (!same && !box.contains(document.activeElement)) from = mark();
    redraw(() => draw(item));
    syncList();
    syncOverlays();
    if (!same) box.scrollTop = 0;
    if (opened || (!same && detailsOverlay.matches)) focusDetails(box);
    return;
  }
  const place = from;
  from = null;
  syncList();
  syncOverlays();
  box.replaceChildren();
  if (!opened) return;
  if (place?.el.isConnected) {
    restore(place);
    if (document.activeElement === place.el) return;
  }
  const opener = resultFor(list.filter(({ row }) => !row.closest("[hidden]")), before)?.control;
  if (opener) opener.focus({ preventScroll: true });
  else if (place) restore(place);
  else $("#view h1")?.focus({ preventScroll: true });
}

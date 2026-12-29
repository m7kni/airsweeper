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
import { $, $$, h } from "./dom.js";
import { mark, redraw, restore } from "./focus.js";
import { icon } from "./icons.js";
import { button } from "./parts.js";
import { address, openItem } from "./router.js";

const unfolded = new Set();
let sections = [];
let shown;
let stop;
let from;
let conversation;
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
  if (!fold) return h("section", {}, title && h("h3", {}, title), body);
  const toggle = (event) => unfolded[event.target.open ? "add" : "delete"](name);
  return h("details", { open: unfolded.has(name), on: { toggle } }, h("summary", {}, title), body);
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
  const top = h("div", { class: "p-top" }, placeholder, close);
  const heading = h("h2", { tabindex: "-1" }, "Details");
  const head = ({ icon: picture, dashed, type, title, buttons = [] }) => {
    const mine = h("span", { class: dashed ? "fi dashed" : "fi" }, icon(picture));
    // Leave Close connected: it may already have keyboard focus when the reply arrives.
    placeholder.replaceWith(mine, h("span", { class: "p-type" }, type), ...buttons);
    heading.textContent = title;
  };
  const target = { items: [item], count: 1, address: address() };
  const actions = h("div", { class: "acts" }, actionButtons({ ...target, playable: false }));
  const canQueue = () => redraw(() => actions.replaceChildren(...actionButtons({ ...target, playable: true })));
  $("#panel").replaceChildren(top, heading, actions);
  if (sections.length) $("#panel").append(...sections.map((section) => place(section, item, { signal, load, head, canQueue, announceError })));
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
  const rows = $$("#view [data-key]");
  const holds = (el, one) => (el.dataset.keys?.split(" ") || [el.dataset.key]).includes(one?.key);
  for (const el of rows) el.classList.toggle("open", holds(el, item));
  const before = shown;
  const same = item?.key === before?.key && item?.rec === before?.rec;
  if (same && !again) return;
  shown = item;
  stop?.abort();
  if (errors.textContent) errors.textContent = "";
  stop = new AbortController();
  box.hidden = !item;
  if (item) {
    if (!same && !opened) from = null;
    else if (!same && !box.contains(document.activeElement)) from = mark();
    redraw(() => draw(item));
    syncOverlays();
    if (!same) box.scrollTop = 0;
    if (opened || (!same && detailsOverlay.matches)) focusDetails(box);
    return;
  }
  const place = from;
  from = null;
  syncOverlays();
  box.replaceChildren();
  if (!opened) return;
  if (place?.el.isConnected) {
    restore(place);
    if (document.activeElement === place.el) return;
  }
  const opener = rows.map((el) => holds(el, before) && $("[data-open]", el)).find(Boolean);
  if (opener) opener.focus({ preventScroll: true });
  else if (place) restore(place);
  else $("#view h1")?.focus({ preventScroll: true });
}

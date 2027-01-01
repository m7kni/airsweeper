// Jump to local destinations. Opening a saved search never authorises a Meaning send.
import { link, savedSearchLink } from "./address.js";
import { get } from "./api.js";
import { inform } from "./dialog.js";
import { $, h } from "./dom.js";
import { anchor, button } from "./parts.js";
import { PALETTE_KEY } from "./shortcuts.js";
import { full, ZONES, zone } from "./time.js";

function frequencies(text) {
  const match = /^(\d{1,15})(?:[.,](\d{1,9}))?\s*(khz|mhz|ghz)?$/i.exec(text);
  if (!match) return [];
  const [, whole, fraction = "", unit = "mhz"] = match;
  const places = { khz: 3, mhz: 6, ghz: 9 }[unit.toLowerCase()];
  if (fraction.length > places) return [];
  const hz = Number(whole) * 10 ** places + Number(fraction.padEnd(places, "0"));
  if (!hz || hz >= 1e15) return [];
  const label = `${hz / 1e6} MHz`;
  return [
    [`Search ${label}`, link("search", { filters: { freq: String(hz) } })],
    ...(hz <= 1e11 ? [[`Tune Live to ${label}`, link("live", { filters: { hz } })]] : []),
    [`Open ${label} in Sweep`, link("sweep", { filters: { hz, hidden: "show" } })],
  ];
}

function show(screens) {
  const onlySaved = !screens;
  const stop = new AbortController();
  const input = h("input", { type: "search", "aria-label": onlySaved ? "Find a saved view" : "Find a command",
    placeholder: onlySaved ? "View name" : "Screen, name or frequency", autocomplete: "off" });
  const status = h("span", { role: "status", class: "quiet small" });
  const list = h("div", { class: "jump-list" });
  const box = inform(onlySaved ? "Saved views" : "Command palette", input, status, list,
    onlySaved && anchor("Manage saved views", link("tags", { tab: "saved" })));
  if (onlySaved) box.classList.add("saved-drawer");
  box.addEventListener("close", () => stop.abort());
  list.addEventListener("click", () => box.close());
  input.focus();
  const entries = onlySaved ? [] : [
    ...screens,
    ["Switch theme", () => $("#themeb").click()],
    ...ZONES.filter(([id]) => id !== zone()).map(([id, name]) => [`Time zone: ${name}`, () => {
      const select = $("#zone");
      select.value = id;
      select.dispatchEvent(new Event("change"));
    }]),
  ];
  const errors = [];
  let pending = onlySaved ? 1 : 6;
  let drawn = [];
  function draw() {
    const query = input.value.trim().toLowerCase();
    const hits = entries.filter(([label]) => label.toLowerCase().includes(query));
    if (!onlySaved) hits.unshift(...frequencies(query));
    const note = pending ? "Loading…" : hits.length > 50 ? "Type more to narrow the list." : hits.length ? "" :
      onlySaved && !query ? "Use Save this search to keep a view." : "No matches.";
    status.textContent = [note, ...errors].join(" ");
    // Keep visible destinations in place while asynchronous responses arrive.
    let keep = 0;
    const visible = hits.slice(0, 50);
    while (keep < drawn.length && keep < visible.length && drawn[keep][0] === visible[keep][0]
      && drawn[keep][1] === visible[keep][1]) keep++;
    while (list.childElementCount > keep) list.lastElementChild.remove();
    list.append(...visible.slice(keep).map(([label, action]) =>
      typeof action === "function" ? button(label, action) : anchor(label, action)));
    drawn = visible;
  }
  input.addEventListener("input", draw);
  box.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || event.isComposing) return;
    const target = event.target;
    // Chromium clears a filled search field on Escape instead of closing its dialog.
    if (!onlySaved && target === input && event.key === "Escape") {
      event.preventDefault();
      box.close();
      return;
    }
    if (event.key === "Enter" && target === input) {
      event.preventDefault();
      list.firstElementChild?.click();
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    const options = [input, ...list.children];
    options[(options.indexOf(target) + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length].focus();
  });
  draw();
  async function load(path, key, describe, filters = {}) {
    try {
      const data = await get(path, filters, stop.signal);
      entries.push(...data[key].map(describe));
    } catch (error) {
      if (!stop.signal.aborted) errors.push(`Could not load ${key}.`);
    }
    pending--;
    if (!stop.signal.aborted) draw();
  }
  load("/edits/saved-searches", "searches", (one) => [onlySaved ? one.name : `View: ${one.name}`, savedSearchLink(one)]);
  if (onlySaved) return;
  load("/follows", "follows", ({ id, name }) => [`Follow: ${name}`, link("following", { filters: { id } })]);
  load("/edits/names", "names", ({ id, name, value }) => [`Identity: ${name} (${value})`, link("identity", { filters: { id } })]);
  load("/collections", "collections", ({ id, name }) => [`Collection: ${name}`, link("collections", { filters: { id } })], { short: 1 });
  load("/edits/tags", "tags", ({ name }) => [`Tag: ${name}`, link("search", { filters: { tag: name } })], { names: 1 });
  load("/recordings", "recordings", ({ recording, receiver, start }) => [
    `Recording: ${[full(start), receiver, recording.slice(0, 8)].filter(Boolean).join(" · ")}`,
    link("recordings", { filters: { recording } }),
  ], { limit: 50 });
}

export const savedViews = () => show();

/** Keep the command chord available even when single-letter shortcuts are off. */
export function startPalette(menu) {
  const screens = menu.flatMap(([, items]) => items.map(([screen, label, , tab]) => [label, link(screen, { tab })]));
  screens.push(...["devices", "packets", "measure", "compare", "unusual", "rules"].map((name) => [name[0].toUpperCase() + name.slice(1), link(name)]));
  document.addEventListener("keydown", (event) => {
    if ((!event.ctrlKey && !event.metaKey) || event.altKey || event.shiftKey || event.key.toLowerCase() !== PALETTE_KEY ||
      event.defaultPrevented || event.isComposing || $("dialog[open]")) return;
    event.preventDefault();
    show(screens);
  });
}

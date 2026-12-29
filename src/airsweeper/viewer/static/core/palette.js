// Jump to local destinations. Opening a saved search never authorises a Meaning send.
import { link } from "./address.js";
import { get } from "./api.js";
import { inform } from "./dialog.js";
import { $, h } from "./dom.js";
import { anchor, button } from "./parts.js";
import { ZONES, zone } from "./time.js";

function frequencies(text) {
  const match = /^(\d+)(?:[.,](\d{1,6}))?\s*(?:mhz)?$/i.exec(text);
  if (!match) return [];
  const hz = Number(match[1]) * 1e6 + Number((match[2] || "").padEnd(6, "0"));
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
    placeholder: onlySaved ? "View name" : "Screen, saved view, name or MHz", autocomplete: "off" });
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
  let pending = onlySaved ? 1 : 3;
  function draw() {
    const query = input.value.trim().toLowerCase();
    const hits = entries.filter(([label]) => label.toLowerCase().includes(query));
    if (!onlySaved) hits.unshift(...frequencies(query));
    const note = pending ? "Loading…" : hits.length > 50 ? "Type more to narrow the list." : hits.length ? "" :
      onlySaved && !query ? "Use Save this search to keep a view." : "No matches.";
    status.textContent = [note, ...errors].join(" ");
    // Replies only append destinations. Keep the focused row while later groups arrive.
    const keep = list.contains(document.activeElement) ? list.childElementCount : 0;
    if (!keep) list.replaceChildren();
    list.append(...hits.slice(keep, 50).map(([label, action]) =>
      typeof action === "function" ? button(label, action) : anchor(label, action)));
  }
  input.addEventListener("input", draw);
  box.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    const target = event.target;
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
  async function load(path, key, describe) {
    try {
      const data = await get(path, {}, stop.signal);
      entries.push(...data[key].map(describe));
    } catch (error) {
      if (!stop.signal.aborted) errors.push(`Could not load ${key}.`);
    }
    pending--;
    if (!stop.signal.aborted) draw();
  }
  load("/edits/saved-searches", "searches", (one) => [onlySaved ? one.name : `View: ${one.name}`, link("search", one)]);
  if (onlySaved) return;
  load("/follows", "follows", ({ id, name }) => [`Follow: ${name}`, link("following", { filters: { id } })]);
  load("/edits/names", "names", ({ id, name, value }) => [`Identity: ${name} (${value})`, link("identity", { filters: { id } })]);
}

export const savedViews = () => show();

/** Keep the command chord available even when single-letter shortcuts are off. */
export function startPalette(menu) {
  const screens = menu.flatMap(([, items]) => items.map(([screen, label, , tab]) => [label, link(screen, { tab })]));
  screens.push(...["devices", "packets", "measure", "compare", "unusual", "rules"].map((name) => [name[0].toUpperCase() + name.slice(1), link(name)]));
  document.addEventListener("keydown", (event) => {
    if ((!event.ctrlKey && !event.metaKey) || event.altKey || event.shiftKey || event.key.toLowerCase() !== "k" ||
      event.defaultPrevented || event.isComposing || $("dialog[open]")) return;
    event.preventDefault();
    show(screens);
  });
}

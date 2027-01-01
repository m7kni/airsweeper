// Export items to a CSV or JSON file. The server writes the file as a job, so a card at the foot of
// the page shows how far it is. The card stays when the screen changes or the page is loaded again.
//
// What is exported is a fixed list. For every match it is made with the marker of the list on the
// page, so items that arrived since are not in it. If its number is not the one on the button, the
// dialog says the number and waits for a second press.
import { ApiError, get, send } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { $, h, styles } from "../core/dom.js";
import { watchChanges } from "../core/events.js";
import { count } from "../core/format.js";
import { roleHeading, statusName } from "../core/names.js";
import { button, field } from "../core/parts.js";
import { freezeMatches, many } from "../core/results.js";

const KEY = "airsweeper-export:"; // and the id. One key for each, so that tabs do not overwrite each other
const PAUSE = 1000;
const LONG_PAUSE = 5000; // while the viewer cannot be reached
const items = (n) => many(n, ["item", "items"]);
const OVER = ["done", "failed", "cancelled", "expired"];

// ---- The cards
//
// The page holds its cards itself. The storage of the browser, which can be off or full, only brings
// them back when the page is loaded again and tells the other tabs. So it is read once, at the start.

const cards = new Map(); // by the id of the export
const mine = new Set(); // started in this page, so the file is fetched as soon as it is there
let stop, retry;
let size;
let asking = false;
let again = false;
const active = () => [...cards.values()].some((card) => !OVER.includes(card.state));

function unwatch() {
  stop?.();
  stop = null;
  clearTimeout(retry);
}

/** The id of an export in a key of the storage, if the key is one of ours. */
const named = (key) => key?.startsWith(KEY) && /^[0-9a-f-]{36}$/.test(key.slice(KEY.length)) && key.slice(KEY.length);

/** The exports that were kept, the oldest first. */
function kept() {
  try {
    return Object.entries(localStorage).filter(([key]) => named(key))
      .sort(([, a], [, b]) => a - b).map(([key]) => named(key));
  } catch {
    return [];
  }
}

function keep(id) {
  try {
    localStorage.setItem(KEY + id, Date.now());
  } catch {
    // The card lasts until the page closes.
  }
}

function forget(id) {
  try {
    localStorage.removeItem(KEY + id);
  } catch {
    // Then it was not kept either.
  }
}

function box() {
  let found = $("#exports");
  if (!found) {
    // Without its positioning rules the tray would briefly take a column from the results.
    found = h("section", { id: "exports", "aria-label": "Exports", hidden: true });
    document.body.append(found);
    styles("actions/export.css").then(() => { found.hidden = false; });
    // The notice and the mobile page need the actual height as cards change or wrap.
    const exports = found;
    size = new ResizeObserver(() => {
      document.documentElement.style.setProperty("--export-height", `${exports.offsetHeight}px`);
    });
    size.observe(exports);
  }
  return found;
}

function add(id) {
  if (cards.has(id)) return;
  const title = h("b", {}, "Export");
  const text = h("p", { class: "small", role: "status" });
  const bar = h("progress", { max: 1, value: 0, "aria-label": "Progress of the export" });
  const rows = h("p", { class: "quiet small num" });
  const acts = h("div", { class: "acts" });
  const node = h("article", { "data-id": id }, title, text, bar, rows, acts);
  cards.set(id, { node, title, text, bar, rows, acts, state: null });
  box().append(node);
}

function drop(id) {
  const card = cards.get(id);
  if (!card) return;
  const had = card.node.contains(document.activeElement);
  card.node.remove();
  cards.delete(id);
  if (!active()) unwatch();
  if (!cards.size) {
    size.disconnect();
    document.documentElement.style.removeProperty("--export-height");
    $("#exports")?.remove();
  }
  if (had) ($("#exports button, #exports a") || $("#main")).focus();
}

function dismiss(id) {
  forget(id);
  drop(id);
}

// Use the mounted status for errors too, without reading out the row count on every poll.
function describe(card, message, problem = false) {
  if (!card.node.isConnected) return;
  if (card.text.textContent !== message) card.text.textContent = message;
  card.text.classList.toggle("problem", problem);
}

async function cancel(id, pressed) {
  if (pressed.hasAttribute("aria-disabled")) return;
  pressed.setAttribute("aria-disabled", "true"); // Keep focus while the request is in flight.
  const card = cards.get(id);
  try {
    await send("POST", `/jobs/${id}/cancel`);
    look();
  } catch (error) {
    describe(card, `Not cancelled. ${error.message}`, true);
    pressed.removeAttribute("aria-disabled");
  }
}

/** Fetch the file, or say on the card why it is not given out. */
async function download(id, pressed) {
  const card = cards.get(id);
  if (!card || pressed.disabled) return;
  const had = pressed === document.activeElement; // a disabled button loses the focus
  pressed.disabled = true;
  card.rows.textContent = "Checking the file.";
  let refused = false;
  try {
    const { file } = await get(`/exports/${id}/check`);
    describe(card, card.said);
    const link = h("a", { href: file, download: true });
    link.click(); // the server checks again before it sends anything
  } catch (error) {
    describe(card, error.message, true);
    refused = error.status === 410; // for good. Any other trouble may pass
  }
  card.rows.textContent = "";
  pressed.disabled = false;
  if (refused) pressed.remove();
  if (had && cards.has(id)) card.acts.firstElementChild.focus();
}

function draw(id, found) {
  const card = cards.get(id);
  if (!card) return;
  const { state, written, items: n } = found;
  card.title.textContent = `Export of ${items(n)} as ${found.format.toUpperCase()}`;
  card.bar.value = found.share;
  card.bar.hidden = OVER.includes(state);
  card.rows.textContent = OVER.includes(state) ? "" : `${count(written)} of ${count(n)} rows written`;
  if (card.state === state) {
    describe(card, card.said); // Clear a temporary error on the first successful poll.
    return;
  }
  card.state = state;
  const had = card.acts.contains(document.activeElement);
  // Only a change of the state is read out, and not each step.
  const skipped = found.skipped ? ` ${count(found.skipped)} frames skipped.` : "";
  card.said = found.message ||
    { waiting: "It waits for its turn.", running: "It is being written.", done: `The file has ${many(n, ["row", "rows"])}. It is kept for a day.${skipped}` }[state] || "";
  describe(card, card.said, state === "failed" || state === "expired");
  const done = found.file && button("Download", (event) => download(id, event.currentTarget), { cls: "small main", icon: "down" });
  card.acts.replaceChildren(...(OVER.includes(state)
    ? [done, button("Dismiss", () => dismiss(id), { cls: "small", aria: `Dismiss the export of ${items(n)}` })].filter(Boolean)
    : [button("Cancel", (event) => cancel(id, event.currentTarget), { cls: "small", aria: `Cancel the export of ${items(n)}` })]));
  if (had) card.acts.firstElementChild.focus();
  if (done && mine.delete(id)) done.click();
}

/** Ask for every export that is not over. While one is left, a next time is always planned. */
async function look() {
  if (!active()) return;
  // A hint, reconnect or new card during the reads needs just one more pass.
  if (asking) { again = true; return; }
  asking = true;
  again = false;
  clearTimeout(retry);
  stop ??= watchChanges("job", look, PAUSE);
  let failed = false;
  for (const [id, card] of [...cards]) {
    if (OVER.includes(card.state)) continue;
    try {
      draw(id, await get(`/exports/${id}`));
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) dismiss(id); // the viewer has other tables now
      else {
        describe(card, `${error.message} The export goes on without this page.`, true);
        failed = true;
      }
    }
  }
  asking = false;
  if (!active()) unwatch();
  else if (again) look();
  else if (failed) {
    unwatch();
    retry = setTimeout(look, LONG_PAUSE);
  }
}

/** Another tab started or dismissed an export. A storage that was emptied (no key) ends no export. */
function follow({ key, newValue }) {
  const id = named(key);
  if (!id) return;
  if (newValue === null) drop(id);
  else {
    add(id);
    look();
  }
}

// ---- Asking for one

async function start(target, fixed, format) {
  let given;
  if (target.items) given = { items: target.items.map(({ key, rec }) => ({ key, recording: rec })) };
  else {
    if (!fixed.list) {
      const list = await freezeMatches(target);
      fixed.list = list;
      if (list.items !== target.count) {
        const now = target.count === null ? `There are ${many(list.items, ["match", "matches"])}.` : `This list now has ${items(list.items)}, and not ${count(target.count)}.`;
        throw new Error(`${now} Press Export again to export ${list.items === 1 ? "it" : "them"}.`);
      }
    }
    given = { selection: fixed.list.selection };
  }
  const { id } = await send("POST", "/exports", { format, ...given });
  mine.add(id);
  add(id);
  keep(id);
  look();
}

function label({ items: chosen, count: n }) {
  if (chosen) return chosen.length === 1 ? "Export 1 item" : `Export ${count(n)} selected`;
  return n === null ? "Export every match" : `Export ${many(n, ["match", "matches"])}`;
}

function run(target) {
  const fixed = {};
  edit({
    title: label(target),
    body: [
      field("Format", {
        name: "format",
        options: [
          ["csv", "CSV, for a spreadsheet"],
          ["json", "JSON, for a program"],
          ["jsonl", "JSONL, one JSON object per line"],
          ["pcapng", "PCAPNG, for Wireshark"],
        ],
        hint: "CSV, JSON and JSONL hold the same rows. JSON keeps lists and groups of values as they are. PCAPNG writes clear raw frames as packets and skips the rest.",
      }),
      h("p", { class: "quiet small" }, "The file has one row for each item, with times in UTC. It has no sound and no samples, only links to them."),
      h("details", { class: "small" }, h("summary", {}, "Technical detail"),
        h("p", {}, "Examples of CSV column headings. The file keeps the stored values."),
        h("dl", {}, ["sender", "receiver", "group"].map((role) => [
          h("dt", {}, roleHeading(role)), h("dd", {}, h("code", {}, `identities.${role}`)),
        ]), h("dt", {}, "Call status"), h("dd", {}, h("code", {}, "call.status"),
          " (for example, ", h("code", {}, "audio"), ` means ${statusName("audio")})`))),
    ],
    save: "Export",
    onSave: ({ format }) => start(target, fixed, format),
  });
}

if (globalThis.window) { // a test loads this file without a page
  addEventListener("storage", follow);
  kept().forEach(add);
  look();
}

export default { icon: "down", label, run };

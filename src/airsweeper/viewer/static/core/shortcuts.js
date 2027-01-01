// Keyboard shortcuts. They do nothing while typing or while a dialog is open.
//
// The player, the edit parts and others add what they can do: command("play", run).
// A shortcut whose command nobody has added does nothing and is not in the help.
import { inform } from "./dialog.js";
import { $, $$, h } from "./dom.js";
import { check } from "./parts.js";
import { keep, settings } from "./settings.js";

const KEYS = {
  "[": ["sidebar", "Collapse or expand the sidebar"],
  "/": ["search", "Go to the search box"],
  j: ["next", "Next result"],
  k: ["previous", "Previous result"],
  Enter: ["open", "Open the result"],
  t: ["tag", "Tag the open item"],
  f: ["favourite", "Favourite the open item"],
  u: ["undo", "Undo the last change"],
  " ": ["play", "Play or pause"],
  Escape: ["close", "Close details"],
  "?": ["help", "Show these shortcuts"],
};
const PLAYER_KEYS = {
  n: ["player-next", "Next queued call"],
  p: ["player-previous", "Previous queued call"],
  ",": ["player-seek-back", "Seek back 5 seconds"],
  ".": ["player-seek-forward", "Seek forward 5 seconds"],
  m: ["player-mute", "Mute or unmute"],
  c: ["player-cleaned", "Switch between original and cleaned sound"],
  "<": ["player-slower", "Lower playback speed"],
  ">": ["player-faster", "Raise playback speed"],
};
const PLACES = { h: "home", s: "search", c: "calls", w: "workbench", l: "live" };
const commands = new Map();
let chordAt = 0;
Object.assign(PLACES, { d: "day", a: "alerts", e: "messages", m: "map", r: "recordings", j: "jobs" });
const PREFIX = "g";
const placeLabels = { live: "Live radio", messages: "Messages and data", recordings: "Recordings and jobs", jobs: "Jobs Centre" };

export const PALETTE_KEY = "k";
export const SELECT_RESULT_KEY = "x";
export const MAP_KEYS = { tracks: "t", labels: "l", fit: "h", isolate: "i" };
export const PLOT_TOOLS = [["m", "Move"], ["z", "Zoom box"], ["r", "Reference"]];

export const command = (name, run) => commands.set(name, run);

export const singleKeysEnabled = () => settings.singleKeyShortcuts !== false;

/** Refresh the shortcut controls after a preference change in this tab or another. */
export function drawShortcuts() {
  const on = singleKeysEnabled();
  if (!on) chordAt = 0;
  $("#topq").placeholder = on ? "Search everything  ( / )" : "Search everything";
  const toggle = $("dialog[open] #single-key-shortcuts");
  if (toggle) toggle.checked = on;
}

const typing = (el) =>
  el.isContentEditable || el.matches("textarea, select, input:not([type=checkbox], [type=radio], [type=range])");

function blocked(event) {
  const { target } = event;
  return event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey || event.altKey ||
    !(target instanceof Element) || $("dialog[open]") || typing(target);
}

function step(by) {
  const rows = $$("#view [data-open]");
  const from = rows.includes(document.activeElement) ? document.activeElement : $("#view .open [data-open]");
  const at = rows.indexOf(from);
  rows[at < 0 ? 0 : Math.max(0, Math.min(rows.length - 1, at + by))]?.focus();
}

export function help() {
  const rows = [...Object.entries(KEYS), ...Object.entries(PLAYER_KEYS)]
    .filter(([, [name]]) => commands.has(name))
    .map(([key, [, text]]) => [key === " " ? "Space" : key, text]);
  const toggle = check("Enable single-key shortcuts", {
    id: "single-key-shortcuts", checked: singleKeysEnabled(), on: { change(event) {
      keep({ singleKeyShortcuts: event.target.checked });
      drawShortcuts();
    } },
  });
  const group = (title, entries, note) => h("div", { role: "group", "aria-label": title },
    h("h3", {}, title), note && h("p", { class: "quiet" }, note),
    h("dl", { class: "keys" }, entries.map(([key, text]) =>
      h("div", {}, h("dt", {}, h("kbd", {}, key)), h("dd", {}, text)))));
  inform("Keyboard shortcuts", toggle,
    h("p", { class: "quiet" }, "This also controls sequential jumps. The command palette and keys on focused controls, such as Enter and Escape, still work when single-key shortcuts are off."),
    group("Across the viewer", [
      [`Ctrl/Cmd + ${PALETTE_KEY.toUpperCase()}`, "Open the command palette to find screens, saved views, tags, collections, recordings or a frequency (kHz, MHz or GHz)"],
      ...rows,
    ],
      "Some actions need an open item or an available player. The same key can have a different action inside a screen."),
    group("Jump to a screen", Object.entries(PLACES).map(([key, screen]) =>
      [`${PREFIX} then ${key}`, placeLabels[screen] || screen[0].toUpperCase() + screen.slice(1)])),
    group("In the command palette", [["Up / Down, Enter, Escape", "Move between matches, open a match or close the palette"]]),
    group("Results and details", [
      [SELECT_RESULT_KEY, "Select or clear the focused result"],
      ["Left / Right, Home / End", "Resize Details when its divider has focus"],
      ["Left / Right, Enter", "Move between or open points on a focused chart"],
      ["Arrow keys", "Seek 5 seconds on the player’s focused position slider"],
    ]),
    group("Map", [
      [MAP_KEYS.tracks, "Toggle tracks"], [MAP_KEYS.labels, "Toggle labels"],
      [MAP_KEYS.fit, "Fit all points"], [MAP_KEYS.isolate, "Isolate or clear a station"],
      ["Arrow keys, + / = / -", "Pan or zoom the focused map"],
      ["Arrow keys, Enter, Escape", "While drawing an area: move, place a point or cancel. Hold Shift for larger steps. Tab also cancels."],
    ], "Track, label, fit and station keys work on the map when Details is closed and you are not drawing an area."),
    group("Workbench plot", [
      ...PLOT_TOOLS, ["a", "Auto-range"], ["Arrow keys, + / = / -", "Pan or zoom"],
      ["Enter", "Focus the visible items list"], ["Space, Arrow keys", "With Reference selected: pin or move the reference cursor"],
    ], "Focus the plot first."),
    group("Listening tests", [
      ["Space, r, s, n", "Play or pause, replay, skip or mark no speech when offered"],
      ["a / b / c", "Play a version in sound or comfort tests"],
      ["0 to 9, Shift + number", "Choose an offered answer; Shift marks exact words in transcript tests"],
      ["Ctrl/Cmd + Enter", "Save while typing heard words"], ["Alt + Left / R / S", "In a words test: rewind, replay or skip while editing"],
    ]),
    group("Name suggestions", [
      ["Up / Down or j / k, Home / End", "Move through the focused suggestion list"],
      ["Left / Right, Enter, r", "Compare candidates, edit a name or focus Refuse"],
    ]));
}

/** go(screen) opens a screen. */
export function startShortcuts(go) {
  command("next", () => step(1));
  command("previous", () => step(-1));
  command("open", null); // Enter presses the button of the row that has the focus
  command("help", help);
  drawShortcuts();
  // A deliberate jump takes precedence over the second key’s local action, not over typing.
  document.addEventListener("keydown", (event) => {
    if (event.repeat) return;
    const started = chordAt;
    chordAt = 0;
    const { key, target } = event;
    if (!singleKeysEnabled() || event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey ||
        event.altKey || !(target instanceof Element) || $("dialog[open]") || typing(target)) return;
    if (key === PREFIX) chordAt = Date.now();
    else if (started && Date.now() - started < 1200 && Object.hasOwn(PLACES, key)) {
      event.preventDefault();
      event.stopPropagation();
      go(PLACES[key]);
    }
  }, true);
  document.addEventListener("keydown", (event) => {
    const { key, target } = event;
    if (blocked(event)) return;
    if (!singleKeysEnabled() && key.length === 1) return;
    if (key === " " && target.closest("button, a, summary, input, audio[controls], [tabindex='0']")) return;
    if (event.repeat && key !== "j" && key !== "k") return;
    const run = Object.hasOwn(KEYS, key) && commands.get(KEYS[key][0]);
    if (!run) return;
    event.preventDefault();
    run();
  });
  // Let navigation prefixes and screen-specific bindings claim the key before the queue.
  window.addEventListener("keydown", (event) => {
    const { key, target } = event;
    if (!Object.hasOwn(PLAYER_KEYS, key) || blocked(event) || !singleKeysEnabled() || event.repeat ||
        target.closest("input, audio[controls], video[controls], [role=slider], [role=separator]")) return;
    const run = commands.get(PLAYER_KEYS[key][0]);
    if (!run) return;
    event.preventDefault();
    run();
  });
}

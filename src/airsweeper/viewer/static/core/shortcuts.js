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
  rows.push(["g then h, s, c, w, l", "Home, Search, Calls, Workbench, Live"]);
  const toggle = check("Enable single-key shortcuts", {
    id: "single-key-shortcuts", checked: singleKeysEnabled(), on: { change(event) {
      keep({ singleKeyShortcuts: event.target.checked });
      drawShortcuts();
    } },
  });
  inform("Keyboard shortcuts", toggle,
    h("p", { class: "quiet" }, "This also controls ‘g then’ navigation. Enter and Escape still work when shortcuts are off."),
    h("dl", { class: "keys" },
      rows.map(([key, text]) => h("div", {}, h("dt", {}, h("kbd", {}, key)), h("dd", {}, text)))));
}

/** go(screen) opens a screen. */
export function startShortcuts(go) {
  command("next", () => step(1));
  command("previous", () => step(-1));
  command("open", null); // Enter presses the button of the row that has the focus
  command("help", help);
  drawShortcuts();
  document.addEventListener("keydown", (event) => {
    const { key, target } = event;
    if (blocked(event)) return;
    if (!singleKeysEnabled() && key.length === 1) return;
    if (key === " " && target.closest("button, a, summary, input, audio[controls], [tabindex='0']")) return;
    if (event.repeat && key !== "j" && key !== "k") return;
    const place = chordAt && Date.now() - chordAt < 1200 && Object.hasOwn(PLACES, key) && PLACES[key];
    chordAt = key === "g" ? Date.now() : 0;
    const run = place ? () => go(place) : Object.hasOwn(KEYS, key) && commands.get(KEYS[key][0]);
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

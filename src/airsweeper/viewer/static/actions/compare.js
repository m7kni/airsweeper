// Pins belong to this tab, including after a reload. Shared addresses still carry both places.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { inform } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { mhz } from "../core/format.js";
import { button } from "../core/parts.js";
import { go } from "../core/router.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const PIN_KEY = "airsweeper.compare-pins";
const sides = ["A", "B"];
const changes = new EventTarget();
const pins = {};
try {
  const saved = JSON.parse(sessionStorage.getItem(PIN_KEY));
  for (const side of sides) {
    const pin = saved?.[side];
    if (typeof pin?.key === "string" && /^[0-9a-f]{64}$/i.test(pin.key)
        && typeof pin?.rec === "string" && /^[0-9a-f]{32}$/i.test(pin.rec)) pins[side] = pin;
  }
} catch { /* Pins still work until the page reloads. */ }

function keep(...chosen) {
  for (const [side, pin] of chosen) {
    if (pin) pins[side] = { key: pin.key, rec: pin.rec };
    else delete pins[side];
  }
  try {
    if (pins.A || pins.B) sessionStorage.setItem(PIN_KEY, JSON.stringify(pins));
    else sessionStorage.removeItem(PIN_KEY);
  } catch { /* No storage is required to follow a comparison address. */ }
  changes.dispatchEvent(new Event("change"));
}

function describe(side) {
  const pin = pins[side];
  if (!pin) return `${side}: empty`;
  const label = h("span", {}, `${side}: ${pin.key.slice(0, 10)}`);
  get(`/items/${encodeURIComponent(pin.key)}`, { recording: pin.rec }).then((found) => {
    const heard = Array.isArray(found.heard) ? found.heard : [];
    const t = heard.find((part) => part.name === "t")?.value;
    const hz = Number(heard.find((part) => part.name === "freq_hz")?.value);
    const when = t && !Number.isNaN(Date.parse(t)) ? `${full(Date.parse(t))} · ` : "";
    label.textContent = `${side}: ${when}${Number.isFinite(hz) ? mhz(hz) : pin.key.slice(0, 10)}`;
  }).catch(() => label.append(" (details unavailable)"));
  return label;
}

/** Open a comparison directly, with A and B in the order given. */
export function openPair(a, b, tab) {
  keep(["A", a], ["B", b]);
  go(link("compare", {
    filters: { key: a.key, recording: a.rec, other: b.key, second: b.rec },
    tab,
  }));
}

function compare() {
  openPair(pins.A, pins.B);
}

/** Show the current tab's comparison pins without affecting the open comparison. */
export function pinControls(signal, open = false) {
  const badge = h("span", { class: "badge", role: "status" });
  const clear = button("Clear pins", () => {
    keep(...sides.map((side) => [side, null]));
    badge.focus();
  }, { cls: "small" });
  const visit = open && button("Compare pinned results", compare, { cls: "small" });
  badge.tabIndex = -1;
  function draw() {
    const n = sides.filter((side) => pins[side]).length;
    badge.textContent = `${n} ${n === 1 ? "pin" : "pins"}`;
    clear.disabled = n === 0;
    if (visit) visit.hidden = n !== 2;
  }
  changes.addEventListener("change", draw, { signal });
  draw();
  return h("div", { class: "acts" }, badge, clear, visit);
}

export default {
  applies: ({ items }) => items?.length === 1 || items?.length === 2,
  label: ({ items }) => items.length === 2 ? "Compare A and B" : "Pin for comparison",
  run({ items }) {
    if (items.length === 2) {
      keep(...sides.map((side, i) => [side, items[i]]));
      compare();
      return;
    }
    const lifecycle = new AbortController();
    const labels = h("p", { class: "quiet" });
    const refresh = () => labels.replaceChildren(describe("A"), " · ", describe("B"));
    const dialog = inform("Pin for comparison", h("p", {}, "Pin one result on each side to open both signals."),
      h("div", { class: "acts" }, sides.map((side) => button(`Pin ${side}`, () => {
        keep([side, items[0]]);
        dialog.close();
        if (pins.A && pins.B) compare();
        else toast(`Pinned ${side}. Choose another result to compare.`);
      }))),
      labels, pinControls(lifecycle.signal));
    refresh();
    changes.addEventListener("change", refresh, { signal: lifecycle.signal });
    dialog.addEventListener("close", () => lifecycle.abort(), { once: true });
  },
};

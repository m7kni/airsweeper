// Pins belong to this tab. The comparison address carries both public places, not local state.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { inform } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { mhz } from "../core/format.js";
import { button } from "../core/parts.js";
import { go } from "../core/router.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const pins = {};

function describe(side) {
  const pin = pins[side];
  if (!pin) return `${side}: empty`;
  const label = h("span", {}, `${side}: ${pin.key.slice(0, 10)}`);
  get(`/recordings/${encodeURIComponent(pin.rec)}/overlay-source`, { key: pin.key }).then(({ item, start }) => {
    label.textContent = `${side}: ${full(Date.parse(start) + item.second * 1000)} · ${mhz(item.freq_hz)}`;
  }).catch(() => label.append(" (details unavailable)"));
  return label;
}

function compare() {
  const { A, B } = pins;
  go(link("compare", { filters: { key: A.key, recording: A.rec, other: B.key, second: B.rec } }));
}

export default {
  applies: ({ items }) => items?.length === 1 || items?.length === 2,
  label: ({ items }) => items.length === 2 ? "Compare A and B" : "Pin for comparison",
  run({ items }) {
    if (items.length === 2) {
      [pins.A, pins.B] = items;
      compare();
      return;
    }
    const dialog = inform("Pin for comparison", h("p", {}, "Pin one result on each side to open both signals."),
      h("div", { class: "acts" }, ["A", "B"].map((side) => button(`Pin ${side}`, () => {
        pins[side] = items[0];
        dialog.close();
        if (pins.A && pins.B) compare();
        else toast(`Pinned ${side}. Choose another result to compare.`);
      }))),
      h("p", { class: "quiet" }, describe("A"), " · ", describe("B")));
  },
};

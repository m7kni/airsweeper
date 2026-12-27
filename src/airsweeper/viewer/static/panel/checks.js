// How far the item can be trusted. The four questions are apart, because none answers another.
import { h } from "../core/dom.js";
import { about, line, lines } from "./shared/item.js";

const GROUPS = [
  ["corrected", "Corrected bits"],
  ["certainty", "Decoder certainty"],
  ["other", "Other readings"],
];

export default {
  title: "Checks",
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found) return null;
    const { checks } = found;
    return h("div", { class: "checks" }, lines(checks.payload), GROUPS.map(([name, label]) =>
      checks[name].length ? lines(checks[name].map((part) => (checks[name].length > 1 ? part : { ...part, label })))
        : h("dl", {}, line(label, h("span", { class: "quiet" }, "not given by the decoder")))));
  },
};

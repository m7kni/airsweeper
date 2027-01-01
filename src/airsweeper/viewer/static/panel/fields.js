// Every field of the decoder that nothing above has shown.
import { h } from "../core/dom.js";
import { about, callParts, lines } from "./shared/item.js";

export default {
  title: "All other fields",
  fold: true,
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found || found.partial_decode) return null; // Unverified fields stay beside the warning.
    const { fields } = callParts(found);
    if (!fields.length) return h("p", { class: "quiet" }, "The decoder gave no other fields.");
    return h("div", {}, h("p", { class: "quiet small" }, "Choose a value to find other items that have it."), lines(fields));
  },
};

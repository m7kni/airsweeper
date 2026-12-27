// The radios and devices that the item names, each with the number of all its items and a link to them.
import { link } from "../core/address.js";
import { h } from "../core/dom.js";
import { anchor } from "../core/parts.js";
import { many } from "../core/results.js";

export default {
  title: "Radios and devices",
  async render({ key, rec }, ctx) {
    const { identities, state } = await ctx.load(`/identities/item/${encodeURIComponent(key)}`, { recording: rec });
    if (!identities.length) return null;
    const total = (one) => `${state === "stale" ? "at least " : ""}${many(one.events, ["item", "items"])}`;
    return h("ul", { class: "plain" }, identities.map((one) =>
      h("li", {}, h("span", {}, one.name ? `${one.name} (${one.value})` : one.value, h("span", { class: "quiet small" }, ` on ${one.scheme}, ${one.roles.join(" and ")}`)),
        h("span", {}, anchor("All activity", link("identity", { filters: { id: one.id } }),
          { cls: "", aria: `All activity of ${one.value} on ${one.scheme}` }), `: ${total(one)}`))));
  },
};

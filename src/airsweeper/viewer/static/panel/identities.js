// The radios and devices that the item names, each with the number of all its items and a link to them.
import { link } from "../core/address.js";
import { h } from "../core/dom.js";
import { identityUse, schemeName } from "../core/names.js";
import { anchor } from "../core/parts.js";
import { many } from "../core/results.js";
import { about } from "./shared/item.js";

export default {
  title: "Radios and devices",
  async render(item, ctx) {
    const { key, rec } = item;
    if ((await about(item, ctx))?.partial_decode) return null;
    const { identities, state } = await ctx.load(`/identities/item/${encodeURIComponent(key)}`, { recording: rec });
    if (!identities.length) return null;
    const total = (one) => `${state === "stale" ? "at least " : ""}${many(one.events, ["item", "items"])}`;
    return h("ul", { class: "plain" }, identities.map((one) =>
      h("li", {}, h("span", {}, one.name ? `${one.name} (${one.value})` : one.value, h("span", { class: "quiet small" }, ` on ${identityUse(one.scheme, one.roles)}`)),
        h("span", {}, anchor("All activity", link("identity", { filters: { id: one.id } }),
          { cls: "", aria: `All activity of ${one.value} on ${schemeName(one.scheme)}` }), `: ${total(one)}`))));
  },
};

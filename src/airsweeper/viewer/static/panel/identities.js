// Keep an item's roles, filters, names and activity together, even while totals catch up.
import { link } from "../core/address.js";
import { h } from "../core/dom.js";
import { askName } from "../core/editing.js";
import { roleHeading, schemeName } from "../core/names.js";
import { anchor, button } from "../core/parts.js";
import { many } from "../core/results.js";
import { about, show } from "./shared/item.js";

function row(one, roles, totals, writable) {
  const system = schemeName(one.scheme);
  const target = `${one.value} on ${system}`;
  const label = one.name ? `${one.name} (${one.value})` : one.value;
  const path = link("identity", { filters: { id: one.id } });
  const action = one.name ? "Rename" : "Name";
  const count = totals?.identities.find((who) => who.id === one.id)?.events;
  const prefix = totals?.state === "stale" ? "at least " : "";
  return h("div", {}, h("dt", {}, roles.map((role) => roleHeading(role, one.scheme)).join(", ")),
    h("dd", {},
      anchor(label, path, { cls: "", aria: `${label} on ${system}` }),
      h("small", { class: "quiet" }, ` on ${system} `),
      writable && button(action, () => askName(one), { cls: "link", name: `Name ${target}`, aria: `${action} ${target}` }),
      one.find && [" ", show({ label: target, value: one.value, find: one.find }, "Find")],
      h("div", {}, anchor("All activity", path, { cls: "", aria: `All activity of ${target}` }),
        count != null && `: ${prefix}${many(count, ["item", "items"])}`)));
}

export default {
  title: "Radios and devices",
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found?.identities.length || found.partial_decode) return null;
    const [totals, edits] = await Promise.allSettled([
      ctx.load(`/identities/item/${encodeURIComponent(item.key)}`, { recording: item.rec }),
      ctx.load(`/edits/items/${found.key}`, { recording: found.recording }),
    ]);
    const groups = Map.groupBy(found.identities, (who) => who.id);
    return h("dl", {}, Array.from(groups.values(), (people) =>
      row(people[0], people.map((who) => who.role), totals.value, edits.value?.available && edits.value.writable)));
  },
};

// Incident views use the same frozen pages as the activity table. They never fetch a second list.
import { h } from "../core/dom.js";
import { count } from "../core/format.js";
import { systemName } from "../core/names.js";
import { button } from "../core/parts.js";
import { called, play, playable } from "./trunked-play.js";
import { trunkedTimeline } from "./trunked-timeline.js";

/** Plot calls and only those grants with an observed traffic frequency. */
export function channels(callLink) {
  const node = h("div", { class: "trunk-incident" });
  const events = [];
  async function append(rows, more) {
    for (const row of rows) {
      const label = row.to.map(called).join(", ");
      if (row.kind === "call") events.push({ ...row, label, href: callLink(row, row.key) });
      else if (row.possible_call) events.push({ ...row, label: `${label} (possible match)`,
        freq_hz: row.possible_call.freq_hz, slot: row.grant_slot, href: callLink(row, row.possible_call.key) });
    }
    const chart = await trunkedTimeline(events);
    const details = chart.querySelector("details");
    if (details) details.open = Boolean(node.querySelector("details[open]"));
    node.replaceChildren(chart, h("p", { class: "quiet small" },
      more && "Only loaded rows are plotted. Show more to extend the chart. ",
      "A grant appears on the channel of a possible matching call, not its signalling channel. Other grants stay in the activity table."));
  }
  return { node, append };
}

/** Build a fresh, time-ordered player queue on request. Keep choices when older pages arrive. */
export function scanner() {
  const groups = new Map();
  const calls = [];
  const cards = h("ul", { class: "cards trunk-groups" });
  const summary = h("span", { role: "status" });
  const start = button("Play incident", () => play(queue()), { cls: "main", disabled: true });
  const node = h("section", { class: "trunk-incident", "aria-label": "Scanner wall" },
    h("h2", {}, "Scanner wall"),
    h("p", { class: "quiet" }, "Hold to hear only selected talkgroups. Avoid mutes a group. Priority groups play first, oldest first within each set. Changes apply the next time you play."),
    h("div", { class: "acts" }, start, summary), cards);
  let more;
  function queue() {
    const held = [...groups.values()].some((g) => g.hold);
    // Pages arrive newest first. Keep that deterministic tie order when reversing them.
    const chosen = calls.filter(({ group }) => !group.avoid && (!held || group.hold)).reverse();
    return chosen.sort((a, b) => Number(b.group.priority) - Number(a.group.priority)).map(({ call }) => call);
  }
  function refresh() {
    const n = queue().length;
    start.disabled = !n;
    summary.textContent = `${count(n)} of ${count(calls.length)} stored group calls selected.` +
      (more ? " Show more to include older calls." : "");
    for (const group of groups.values()) {
      group.total.textContent = `${count(group.n)} stored`;
      for (const [key, control] of group.controls) control.setAttribute("aria-pressed", String(group[key]));
    }
  }
  function card(person) {
    const name = `${systemName(person.id.split(":")[0])} ${called(person)}`;
    const group = { n: 0, hold: false, avoid: false, priority: false, total: h("span", { class: "quiet" }), controls: new Map() };
    for (const key of ["Hold", "Avoid", "Priority"]) {
      const flag = key.toLowerCase();
      group.controls.set(flag, button(key, () => {
        group[flag] = !group[flag];
        if (flag === "hold" && group.hold) group.avoid = false;
        if (flag === "avoid" && group.avoid) group.hold = false;
        refresh();
      }, { cls: "small", aria: `${key} ${name}`, pressed: false }));
    }
    cards.append(h("li", { class: "card" }, h("h3", {}, name), group.total, h("div", { class: "acts" }, [...group.controls.values()])));
    groups.set(person.id, group);
    return group;
  }
  function append(rows, after) {
    more = after;
    for (const call of rows) {
      if (!playable(call) || call.to.length !== 1) continue;
      const [person] = call.to;
      if (!person.id.split(":")[0].endsWith("-group")) continue;
      const group = groups.get(person.id) || card(person);
      group.n++;
      calls.push({ call, group });
    }
    refresh();
  }
  return { node, append };
}

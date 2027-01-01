// Incident views keep the same selection and frozen import marker as the activity table.
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { count } from "../core/format.js";
import { systemName } from "../core/names.js";
import { button, note } from "../core/parts.js";
import { called, play, playable } from "./play.js";
import { trunkedTimeline } from "./timeline.js";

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

const WALL_GROUPS = 8;
const WALL_CALLS = 40;
const compare = (a, b) => a < b ? -1 : a > b ? 1 : 0;

/** Seed playable talkgroups from summary ranks, then merge later activity pages. */
export function scanner(scope, signal) {
  const groups = new Map();
  const calls = new Map();
  const cards = h("ul", { class: "cards trunk-groups" });
  const summary = h("span", { role: "status" });
  const start = button("Play incident", () => play(queue()), { cls: "main", disabled: true });
  const progress = h("div", { "aria-live": "polite" });
  const node = h("section", { class: "trunk-incident", "aria-label": "Scanner wall" },
    h("h2", {}, "Scanner wall"),
    h("p", { class: "quiet" }, "Hold to hear only selected talkgroups. Avoid mutes a group. Priority groups play first, oldest first within each set. Changes apply the next time you play."),
    h("div", { class: "acts" }, start, summary), progress, cards);
  let loading = String(scope.kind) === "call";
  let more;
  function queue() {
    const held = [...groups.values()].some((g) => g.hold);
    const chosen = [...calls.values()].filter(({ group }) => !group.avoid && (!held || group.hold));
    return chosen.sort((a, b) => Number(b.group.priority) - Number(a.group.priority)
      || compare(a.call.t, b.call.t) || compare(a.call.key, b.call.key) || compare(a.call.recording, b.call.recording))
      .map(({ call }) => call);
  }
  function refresh() {
    const n = queue().length;
    start.disabled = loading || !n;
    summary.textContent = `${count(n)} of ${count(calls.size)} stored group calls selected.` +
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
  function collect(rows) {
    for (const call of rows) {
      if (!playable(call) || call.to.length !== 1) continue;
      const [person] = call.to;
      const key = `${call.recording}:${call.key}`;
      if (!person.id.split(":")[0].endsWith("-group") || calls.has(key)) continue;
      const group = groups.get(person.id) || card(person);
      group.n++;
      calls.set(key, { call, group });
    }
  }
  function append(rows, after) {
    more = after;
    collect(rows);
    refresh();
  }
  async function discover() {
    loading = true;
    refresh();
    progress.replaceChildren(note("Finding active talkgroups…"));
    try {
      const ranking = await get("/trunked/summary", { ...scope, view: "groups", sort: "-clear_calls" }, signal);
      const ranked = ranking.rows.filter((row) => row.clear_calls > 0).slice(0, WALL_GROUPS);
      let limited = Boolean(ranking.after || ranking.pending || ranking.total > WALL_GROUPS);
      // Fetch at most two pages at a time. Each group gets its own window, so a
      // busy recent group cannot fill the wall at the expense of older groups.
      for (let i = 0; i < ranked.length; i += 2) {
        const pages = await Promise.all(ranked.slice(i, i + 2).map(async ({ who }) => {
          const page = await get("/trunked/items", { ...scope, group: who.id, talkgroup: undefined, limit: WALL_CALLS }, signal);
          return { ...page, items: page.items.filter(({ to }) => to.length === 1 && to[0].id === who.id) };
        }));
        if (signal.aborted) return;
        for (const page of pages) {
          limited ||= Boolean(page.after);
          collect(page.items);
        }
      }
      if (!signal.aborted) progress.replaceChildren(...(limited ? [note(
        `The wall checks up to ${WALL_CALLS} recent calls per ranked talkgroup, for up to ${WALL_GROUPS} talkgroups. Older or pending activity may be missing.`)] : []));
    } catch (error) {
      if (!signal.aborted) progress.replaceChildren(note(error.message, " ", button("Retry talkgroup discovery", discover, { cls: "small" })));
    } finally {
      loading = false;
      if (!signal.aborted) refresh();
    }
  }
  if (loading) discover();
  return { node, append };
}

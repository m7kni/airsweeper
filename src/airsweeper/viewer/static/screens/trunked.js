// Trunked radio: tabs, filters and drill-downs keep their state in the address.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { bars } from "../core/chart.js";
import { h } from "../core/dom.js";
import { redraw } from "../core/focus.js";
import { count, mhz } from "../core/format.js";
import { anchor, badge, button, facts, field, note, tabs } from "../core/parts.js";
import { table } from "../core/rows.js";
import { message, region } from "../core/states.js";
import { full } from "../core/time.js";
import { times } from "./search.js";

const TABS = [["overview", "Overview"], ["channels", "Channels"], ["groups", "Talkgroups"],
  ["pairs", "Who talks to whom"], ["handsets", "Handsets"], ["frames", "Frames"]];
const SYSTEMS = ["DMR", "NXDN", "TETRA", "MPT 1327", "P25", "EDACS", "SmartNet"];
const ADVANCED = [["network", "Network"], ["site", "Site"], ["opcode", "Opcode"],
  ["service", "Service"], ["colour", "Colour code"], ["protection", "Protection"], ["freq", "Channel (Hz)"]];
const LABELS = new Map([...ADVANCED, ["system", "System"], ["slot", "Slot"], ["group", "Talkgroup"],
  ["radio", "Radio"], ["sender", "From radio"], ["recipient", "To radio or group"], ["from", "From"],
  ["to", "Before"], ["frame", "Frame type"], ["kind", "Kind"]]);
const ACTIVITIES = new Map([["call", "Call"], ["grant", "Grant"], ["registration", "Registration"],
  ["status", "Status"], ["text", "Text"], ["position", "Location"], ["text with position", "Text with location"],
  ["control", "Control frame"], ["reading", "Reading"], ["message", "Message"], ["frame", "Frame"]]);
const views = new WeakMap();
const one = (filters, name) => filters[name]?.[0] ?? "";
const called = ({ name, value }) => (name ? `${name} (${value})` : value);
const who = (person) => anchor(called(person), link("identity", { filters: { id: person.id } }), { cls: "" });
const names = (people) => people.flatMap((person, i) => [i > 0 && ", ", who(person)]);
const activityName = (label) => ACTIVITIES.get(label) || label;
const quantity = (n, label) => `${count(n)} ${label}${n === 1 ? "" : "s"}`;
const col = (label, cell, num = false) => ({ label, cell, num });
const heard = [col("First heard", (x) => full(x.first)), col("Last heard", (x) => full(x.last))];
const stamp = (value) => Number.isNaN(Date.parse(value)) ? value : full(value);
const label = (name, value) => `${LABELS.get(name) || name}: ${["from", "to"].includes(name) ? stamp(value)
  : name === "freq" && /^\d+$/.test(value) ? mhz(Number(value)) : name === "protection" ? (value === "true" ? "Protected" : "Not marked protected") : value}`;

function controls(filters, apply) {
  const input = (name, title, options) => field(title, { id: `trunk-${name}`, name, value: one(filters, name), options, "aria-label": title });
  const submit = (event) => {
    event.preventDefault();
    const changed = Object.fromEntries([...new FormData(event.currentTarget)].map(([name, value]) => [name, value.trim()]));
    apply({ ...filters, ...changed });
  };
  const advanced = ADVANCED.some(([name]) => one(filters, name));
  return h("section", { class: "card trunk-filters", "aria-label": "Trunked radio filters" },
    h("div", { class: "trunk-time" }, times(filters, (update) => apply(update(filters))),
      (one(filters, "from") || one(filters, "to")) && button("All dates", () => apply({ ...filters, from: "", to: "" }), { cls: "small" })),
    h("form", { on: { submit } },
      h("div", { class: "controls" }, input("system", "System", [["", "Any system"], ...SYSTEMS.map((s) => [s, s])]),
        field("Radio identity", { id: "trunk-radio", name: "radio", value: one(filters, "radio"), placeholder: "scheme::value" }),
        input("slot", "Slot"), h("button", { class: "btn main", type: "submit", id: "trunk-apply" }, "Apply filters")),
      h("details", { open: advanced }, h("summary", {}, "Signalling filters"),
        h("div", { class: "controls" }, ADVANCED.map(([name, title]) => input(name, title,
          name === "protection" ? [["", "Any"], ["true", "Protected"], ["false", "Not marked protected"]] : undefined))))));
}

function overview(data, href) {
  const chart = (label, rows) => h("section", { class: "card" }, h("h2", {}, label), bars({ label, rows }));
  const tile = (label, number, url) => h("a", { class: "tile", href: url }, h("span", {}, label), h("b", {}, count(number)));
  return [h("div", { class: "tiles" }, tile("Systems", data.systems, href("channels")),
    tile("Channels", data.channels.total, href("channels")), tile("Talkgroups", data.groups.total, href("groups")),
    tile("Radios", data.handsets.total, href("handsets")), tile("Frames", data.frames, href("frames"))),
  h("div", { class: "two" }, chart("Busiest talkgroups", data.groups.rows.map(({ who: person, events }) => ({ label: called(person),
    value: { value: events, href: href("groups", { group: person.id }) } }))),
  chart("Busiest channels", data.channels.rows.map(({ freq_hz, system, events }) => ({ label: `${mhz(freq_hz)} · ${system}`,
    value: { value: events, href: href("frames", { freq: freq_hz, system }) } }))))];
}

function channels(rows, href) {
  return table({ label: "Trunked channels", rows, columns: [
    col("Channel", (x) => mhz(x.freq_hz), true), col("System", (x) => x.system),
    col("Calls", (x) => count(x.calls), true), col("Control and other frames", (x) => count(x.frames), true),
    col("Items", (x) => count(x.events), true), heard[1], col("", (x) => anchor("Frames", href("frames", { freq: x.freq_hz, system: x.system }), { cls: "" })),
  ] });
}

function groups(rows, href) {
  return h("ul", { class: "cards trunk-groups" }, rows.map(({ who: person, calls, frames, encrypted, events }) =>
    h("li", { class: "card" }, h("h2", {}, who(person)),
      h("p", { class: "quiet small" }, quantity(events, "item")),
      h("div", { class: "trunk-stats" }, facts([["Calls", count(calls)], ["Frames", count(frames)], ["Encrypted", count(encrypted)]])),
      h("div", { class: "acts" }, anchor("Timeline", href("groups", { group: person.id }), { cls: "btn small", aria: `Timeline for ${called(person)}` }),
        anchor("Frames", href("frames", { group: person.id }), { cls: "btn small", aria: `Frames for ${called(person)}` })))));
}

function pairs(rows, href) {
  return table({ label: "Directed pairs", rows, columns: [col("From", (x) => who(x.from)), col("To", (x) => who(x.to)),
    col("Type", (x) => activityName(x.kind)), ...heard,
    col("Items", (x) => anchor(count(x.events), href("handsets", { radio: x.from.id, sender: x.from.id, recipient: x.to.id, kind: x.kind }),
      { cls: "", aria: `${quantity(x.events, "item")} from ${called(x.from)} to ${called(x.to)}` }), true)] });
}

function handsets(rows, href) {
  return table({ label: "Handset activity", rows, columns: [col("Radio", (x) => who(x.who)),
    col("Items", (x) => count(x.events), true), col("Calls", (x) => count(x.calls), true), ...heard,
    col("", (x) => anchor("Timeline", href("handsets", { radio: x.who.id }), { cls: "", aria: `Timeline for ${called(x.who)}` }))] });
}

const RANKINGS = { channels, groups, pairs, handsets };

function ranking(ctx, selected, href, filters) {
  let after;
  let marker;
  let all = ctx.sort === "all";
  const move = (cursor, snapshot, expand = false) => {
    after = cursor;
    marker = snapshot;
    all = expand;
    part.reload();
  };
  const part = region(ctx, {
    label,
    async load(signal) {
      try {
        const data = await get("/trunked/summary", { ...filters, view: selected, all: all ? "yes" : undefined, after, marker }, signal);
        return data.rows?.length || data.events || data.after || after ? data : { state: "empty", title: "No matching trunked activity", text: "Widen the date range or remove a filter." };
      } catch (error) {
        if (!marker) throw error;
        return { failure: error.message };
      }
    },
    show(data) {
      const restart = () => button("Start again", () => move(), { cls: "small" });
      if (data.failure) return note(data.failure, " ", restart());
      const partial = data.after || after;
      const scope = partial && note(
        `Counts and ranks cover ${quantity(data.events, "matching item")} in this section only. `,
        data.after ? `Searched back to ${full(data.searched_back_to)}. ` : "End of history. ",
        data.after && button("Older activity", () => move(data.after, data.marker), { cls: "small" }),
        after && restart());
      if (selected === "overview") return [scope, overview(data, href)];
      if (!data.rows.length) return [scope, message("empty", { title: "No matching entries", text: partial ? "None in this section." : "Widen the date range or remove a filter." })];
      const short = data.rows.length < data.total;
      const noun = { channels: "channel", groups: "talkgroup", pairs: "entry", handsets: "handset" }[selected];
      const total = short ? `Top ${count(data.rows.length)} of ${count(data.total)}`
        : noun === "entry" ? `${count(data.total)} by direction and type` : quantity(data.total, noun);
      const toggle = short ? "Show all" : "Show top 40";
      return [scope, h("div", { class: "controls trunk-rank" }, h("b", {}, total),
        (short || all) && (partial ? button(toggle, () => move(after, data.marker, short), { cls: "small" })
          : anchor(toggle, href(selected, {}, short ? "all" : undefined), { cls: "btn small" }))), RANKINGS[selected](data.rows, href)];
    },
  });
  return part;
}

function itemTable(rows, frames) {
  return table({ label: frames ? "Frames" : "Activity timeline", rows,
    item: (x) => ({ key: x.key, rec: x.recording }), columns: [col("Time", (x) => full(x.t), true),
      col("System", (x) => x.system),
      col(frames ? "Frame type" : "Activity", (x) => h("div", { class: "trunk-activity" },
        frames ? x.frame_type || "Unspecified" : activityName(x.activity), x.encrypted && badge("Encrypted", { icon: "lock" }))),
      col("Channel", (x) => mhz(x.freq_hz), true), col("From", (x) => names(x.from)), col("To", (x) => names(x.to)),
      col("Slot", (x) => x.slot ?? "–", true),
      col("Signal", (x) => anchor("Workbench", link("workbench", { filters: { recording: x.recording, key: x.key } }), { cls: "" })),
    ] });
}

function activity(view, ctx, selected, href, filters) {
  const frames = selected === "frames";
  const query = { ...filters, view: frames ? "frames" : "timeline" };
  let run;
  const part = region(ctx, {
    label,
    load: (signal) => get("/trunked/items", query, signal),
    show(page) {
      const { marker } = page;
      const summary = h("div", { class: "trunk-breakdown", "aria-live": "polite" });
      const news = h("div", { class: "trunk-news", "aria-live": "polite" });
      const arrivalText = h("span");
      let checking = false;
      const finished = h("p", { class: "quiet small", role: "status", tabindex: "-1" });
      const failure = h("div", { role: "alert" });
      const list = itemTable(page.items, frames);
      let after = page.after;
      let length = page.items.length;
      let timer;
      let running = false;
      const counts = new Map();
      let counted = 0;
      let cursor;
      const countRows = async () => {
        summary.replaceChildren(h("p", { class: "quiet" }, "Counting…"));
        try {
          const data = await get("/trunked/summary", { ...query, marker, after: cursor }, ctx.signal);
          if (ctx.signal.aborted) return;
          cursor = data.after;
          counted += data.events;
          for (const { label, events } of data.breakdown) counts.set(label, (counts.get(label) || 0) + events);
          const sorted = [...counts].sort(([a, n], [b, m]) => m - n || a.localeCompare(b));
          redraw(() => summary.replaceChildren(
            h("p", { id: "trunk-total" }, h("b", {}, cursor && "At least ", quantity(counted, frames ? "frame" : "item")),
              cursor && ` · Counts through ${full(data.searched_back_to)} only. `,
              cursor && button("Count further", countRows, { cls: "small" })),
            sorted.length ? h("div", { class: "acts", "aria-label": frames ? "Frame type counts" : "Activity counts", role: "group" },
              sorted.map(([type, events]) => {
                const text = `${frames ? type : activityName(type)} (${count(events)})`;
                return frames && !one(filters, "frame") ? anchor(text, href("frames", { frame: type }), { cls: "btn small" }) : badge(text);
              })) : h("span", { hidden: true })));
        } catch (error) {
          if (!ctx.signal.aborted) redraw(() => summary.replaceChildren(note(error.message, " ", button("Count again", countRows, { cls: "small" }))));
        }
      };
      function arrivals(found) {
        if (!found.count) return;
        const text = `${found.state === "at least" ? "At least " : ""}${quantity(found.count, frames ? "new frame" : "new item")} arrived. `;
        if (arrivalText.textContent !== text) arrivalText.textContent = text;
        if (!news.contains(arrivalText)) news.replaceChildren(note(arrivalText, button("Refresh list", ctx.reload, { cls: "small" })));
      }
      async function poll() {
        if (checking || document.hidden || ctx.signal.aborted) return;
        checking = true;
        try {
          arrivals(await get("/trunked/arrivals", { ...query, marker }, ctx.signal));
        } catch {
          // The old list is still valid. A restart may have expired the marker.
          if (!ctx.signal.aborted && !news.hasChildNodes()) news.replaceChildren(note("Could not check for new items. ", button("Refresh list", ctx.reload, { cls: "small" })));
          stop();
        } finally {
          checking = false;
        }
      }
      const stop = () => { clearInterval(timer); timer = undefined; };
      const start = () => { if (!timer && view.isConnected) timer = setInterval(poll, 20_000); };
      run = { start, stop };
      ctx.signal.addEventListener("abort", stop, { once: true });
      start();
      arrivals(page.arrivals);
      const more = button("Show more", next, { cls: "main" });
      async function next() {
        if (!after || running) return;
        running = true;
        more.setAttribute("aria-busy", "true");
        failure.replaceChildren();
        try {
          const found = await get("/trunked/items", { ...query, after }, ctx.signal);
          if (ctx.signal.aborted) return;
          const tbody = list.querySelector("tbody");
          const rows = itemTable(found.items, frames).querySelector("tbody");
          const first = rows.querySelector("button[data-open]");
          tbody.append(...rows.children);
          length += found.items.length;
          after = found.after;
          arrivals(found.arrivals);
          finished.textContent = after ? `${count(length)} shown · Searched back to ${full(found.searched_back_to)}` : `End of list · ${count(length)} shown`;
          if (document.activeElement === more) (first || finished).focus();
          more.hidden = !after;
        } catch (error) {
          if (!ctx.signal.aborted) failure.replaceChildren(note(error.message, " ", button("Refresh list", ctx.reload, { cls: "small" })));
        } finally {
          running = false;
          more.removeAttribute("aria-busy");
        }
      }
      more.hidden = !after;
      if (after && !length) finished.textContent = `No matches yet. Searched back to ${full(page.searched_back_to)}.`;
      countRows();
      return [summary, news, length || after ? list : message("empty", { title: frames ? "No frames matched" : "No activity matched", text: "Widen the date range or remove a filter." }),
        h("div", { class: "trunk-page" }, more, finished), failure];
    },
  });
  return { ...part, leave: () => run?.stop(), resume: () => run?.start() };
}

function render(view, ctx) {
  const selected = TABS.find(([tab]) => tab === ctx.tab)?.[0] || "overview";
  const filters = ctx.address.filters;
  const href = (tab, extra = {}, sort) => link("trunked", { tab, filters: { ...filters, ...extra }, sort });
  const apply = (changed) => {
    const url = link("trunked", { tab: selected, filters: changed });
    if (url !== location.hash) ctx.go(url, { replace: true });
  };
  const timeline = (selected === "groups" && one(filters, "group")) || (selected === "handsets" && one(filters, "radio"));
  const chosen = selected === "frames" || timeline ? activity(view, ctx, selected, href, filters) : ranking(ctx, selected, href, filters);
  const title = selected === "groups" ? "Talkgroup timeline" : "Handset timeline";
  view.append(...ctx.head("Follow a system, channel, talkgroup or radio down to the individual frames."),
    tabs("Trunked radio views", TABS.map(([tab, name]) => [name, href(tab), selected === tab])),
    h("div", { class: "trunked" }, controls(filters, apply), timeline && h("h2", {}, title), chosen.node));
  views.set(view, chosen);
  chosen.reload();
}

export default { title: "Trunked radio", styles: true, render,
  leave(view) { views.get(view)?.leave?.(); document.querySelector("dialog[open]")?.close(); },
  resume: (view) => views.get(view)?.resume?.() };

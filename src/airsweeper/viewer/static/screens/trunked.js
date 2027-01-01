// Trunked radio: tabs, filters and drill-downs keep their state in the address.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { bars } from "../core/chart.js";
import { h } from "../core/dom.js";
import { count, mhz, seconds } from "../core/format.js";
import { systemName } from "../core/names.js";
import { anchor, badge, button, facts, field, note, tabs } from "../core/parts.js";
import { table } from "../core/rows.js";
import { message, region } from "../core/states.js";
import { tableExport } from "../core/table_export.js";
import { full } from "../core/time.js";
import { version, watchChanges } from "../core/events.js";
import { times } from "./search.js";
import { channels as channelChart, scanner } from "../trunked/incident.js";
import { called, groupPlayer, play, playable } from "../trunked/play.js";

const TABS = [["overview", "Overview"], ["channels", "Channels"], ["groups", "Talkgroups"],
  ["pairs", "Who talks to whom"], ["handsets", "Handsets"], ["affiliations", "Affiliations"],
  ["sites", "Sites & Neighbours"], ["frames", "Frames"], ["timeline", "Timeline"], ["scanner", "Scanner wall"]];
const SYSTEMS = ["DMR", "dPMR", "NXDN", "TETRA", "MPT 1327", "P25", "EDACS", "SmartNet"];
const RADIOS = new Set(["dmr-radio", "nxdn-radio", "nxdn48-radio", "nxdn96-radio", "idas-radio",
  "tetra-ssi", "tetra-tsi", "mpt-radio", "p25-radio", "edacs-radio", "smartnet-radio", "dpmr-radio"]);
const ADVANCED = [["network", "Network"], ["site", "Site"], ["opcode", "Opcode"],
  ["service", "Service"], ["colour", "Colour code"], ["manufacturer", "Manufacturer"], ["grant", "Grant"],
  ["protection", "Protection"], ["freq", "Channel (Hz)"]];
const LABELS = new Map([...ADVANCED, ["system", "System"], ["slot", "Slot"], ["group", "Talkgroup"],
  ["radio", "Radio"], ["sender", "From radio"], ["recipient", "To radio or group"], ["from", "From"],
  ["to", "Before"], ["frame", "Frame type"], ["kind", "Kind"], ["talkgroup", "Talkgroup"], ["activity", "Activity"]]);
const ACTIVITIES = new Map([["call", "Call"], ["grant", "Grant"], ["registration", "Registration"],
  ["status", "Status"], ["text", "Text"], ["position", "Location"], ["text with position", "Text with location"],
  ["control", "Control frame"], ["reading", "Reading"], ["message", "Message"], ["frame", "Frame"]]);
const views = new WeakMap();
const one = (filters, name) => filters[name]?.[0] ?? "";
const activityName = (label) => ACTIVITIES.get(label) || label;
const quantity = (n, label) => `${count(n)} ${label}${n === 1 ? "" : "s"}`;
const waiting = (n, reload) => note(`Counts are incomplete while the viewer checks ${quantity(n, "recording")}. `,
  button("Refresh counts", reload, { cls: "small" }));
const col = (label, cell, num = false) => ({ label, cell, num });
const heard = [col("First heard", (x) => full(x.first)), col("Last heard", (x) => full(x.last))];
const stamp = (value) => Number.isNaN(Date.parse(value)) ? value : full(value);
function identity(id, short = false) {
  const [scheme, , value] = id.split(":");
  if (!value) return id;
  const type = systemName(scheme);
  try {
    return `${short || !type ? "" : type + " "}${decodeURIComponent(value)}`;
  } catch {
    return id;
  }
}
const label = (name, value) => `${LABELS.get(name) || name}: ${["from", "to"].includes(name) ? stamp(value)
  : ["radio", "group", "sender", "recipient"].includes(name) ? identity(value)
  : name === "freq" && /^\d+$/.test(value) ? mhz(Number(value)) : name === "protection" ? (value === "true" ? "Protected" : "Not marked protected") : value}`;

function controls(filters, apply, signal) {
  const input = (name, title, options) => field(title, { id: `trunk-${name}`, name, value: one(filters, name), options, "aria-label": title });
  const current = one(filters, "radio");
  const choices = h("div", { class: "acts", role: "status" });
  let lookup;
  const cancel = () => {
    lookup?.abort();
    choices.replaceChildren();
  };
  const submit = async (event) => {
    event.preventDefault();
    cancel();
    const form = event.currentTarget;
    const changed = Object.fromEntries([...new FormData(form)].map(([name, value]) => [name, value.trim()]));
    const use = (radio) => {
      form.reset();
      cancel();
      const group = one(filters, "group");
      if (group && changed.talkgroup === identity(group, true)) delete changed.talkgroup;
      else changed.group = "";
      apply({ ...filters, ...changed, radio });
    };
    if (!changed.radio || changed.radio.includes(":")) return use(changed.radio);
    if (changed.radio === identity(current, true) && changed.system === one(filters, "system")) return use(current);
    lookup = new AbortController();
    const mine = AbortSignal.any([lookup.signal, signal]);
    try {
      const found = await get("/identities", { value: changed.radio }, mine);
      if (mine.aborted || !form.isConnected) return;
      const radios = found.identities.filter(({ scheme }) => RADIOS.has(scheme) && systemName(scheme).startsWith(changed.system));
      if (radios.length === 1 && !found.more) return use(radios[0].id);
      choices.append(radios.length ? "Choose a radio" : "No radio with this number. Try another system.",
        ...radios.map(({ id }) => button(identity(id), () => use(id), { cls: "small" })));
      choices.querySelector("button")?.focus();
    } catch (error) {
      if (!mine.aborted) choices.textContent = error.message;
    }
  };
  const advanced = ADVANCED.some(([name]) => one(filters, name));
  return h("section", { class: "card trunk-filters", "aria-label": "Trunked radio filters" },
    h("div", { class: "trunk-time" }, times(filters, (update) => apply(update(filters))),
      (one(filters, "from") || one(filters, "to")) && button("All dates", () => apply({ ...filters, from: "", to: "" }), { cls: "small" })),
    h("form", { on: { submit, input: cancel } },
      h("div", { class: "controls" }, input("system", "System", [["", "Any system"], ...SYSTEMS.map((s) => [s, s])]),
        field("Radio identity", { id: "trunk-radio", name: "radio", value: identity(current, true), placeholder: "Radio number" }),
        field("Talkgroup", { id: "trunk-talkgroup", name: "talkgroup", value: one(filters, "talkgroup") || identity(one(filters, "group"), true) }),
        input("slot", "Slot"), h("button", { class: "btn main", type: "submit", id: "trunk-apply" }, "Apply filters")),
      choices,
      h("details", { open: advanced }, h("summary", {}, "Signalling filters"),
        h("div", { class: "controls" }, ADVANCED.map(([name, title]) => input(name, title,
          name === "protection" ? [["", "Any"], ["true", "Protected"], ["false", "Not marked protected"]]
            : name === "grant" ? [["", "Any"], ["true", "Grant"], ["false", "Not a grant"]] : undefined))))));
}

function overview(data, href) {
  const chart = (label, rows, filename, exported, scope) => h("section", { class: "card" }, h("h2", {}, label),
    bars({ label, rows, tableTools: tableExport(filename, exported, { label: `Export ${label}`, scope }) }));
  const tile = (label, number, url) => h(url ? "a" : "div", { class: "tile", href: url }, h("span", {}, label), h("b", {}, count(number)));
  return [h("div", { class: "tiles" }, tile("Systems", data.systems),
    tile("Channels", data.channels.total, href("channels")), tile("Talkgroups", data.groups.total, href("groups")),
    tile("Radios", data.handsets.total, href("handsets")), tile("Frames", data.frames, href("frames"))),
  h("div", { class: "two" }, chart("Busiest talkgroups", data.groups.rows.map(({ who: person, events }) => ({ label: called(person),
    value: { value: events, href: href("groups", { group: person.id }) } })),
  "trunked-overview-talkgroups", data.groups.rows.map(({ events }) => ({ events })), "Ranked counts shown here, without identities"),
  chart("Busiest channels", data.channels.rows.map(({ freq_hz, system, events }) => ({ label: `${mhz(freq_hz)} · ${system}`,
    value: { value: events, href: href("frames", { freq: freq_hz, system }) } })),
  "trunked-overview-channels", data.channels.rows.map(({ freq_hz, system, events }) => ({ freq_hz, system, events })), "Ranked channels shown here"))];
}

function channels(rows, href) {
  return table({ label: "Trunked channels", rows, columns: [
    col("Channel", (x) => mhz(x.freq_hz), true), col("System", (x) => x.system),
    col("Calls", (x) => count(x.calls), true), col("Control and other frames", (x) => count(x.frames), true),
    col("Items", (x) => count(x.events), true), heard[1], col("", (x) => anchor("Frames", href("frames", { freq: x.freq_hz, system: x.system }), { cls: "" })),
  ] });
}

function groups(rows, href, who, ctx, scope) {
  return h("ul", { class: "cards trunk-groups" }, rows.map(({ who: person, calls, frames, encrypted, events }) =>
    h("li", { class: "card" }, h("h2", {}, who(person)),
      h("p", { class: "quiet small" }, quantity(events, "item")),
      h("div", { class: "trunk-stats" }, facts([["Calls", calls ? anchor(count(calls), href("groups", { group: person.id, kind: "call" }),
        { cls: "", aria: `${quantity(calls, "call")} for ${called(person)}` }) : "0"], ["Frames", count(frames)], ["Encrypted", count(encrypted)]])),
      h("div", { class: "acts" }, anchor("Timeline", href("groups", { group: person.id }), { cls: "btn small", aria: `Timeline for ${called(person)}` }),
        anchor("Frames", href("frames", { group: person.id }), { cls: "btn small", aria: `Frames for ${called(person)}` }),
        anchor("Open in Calls", link("calls", { tab: "calls", filters: { id: person.id, from: scope.from, to: scope.to } }),
          { cls: "btn small", aria: `Open in Calls: ${called(person)}` }),
        calls > 0 && groupPlayer(person, ctx, scope)))));
}

function pairs(rows, href, who) {
  return table({ label: "Directed pairs", rows, columns: [col("From", (x) => who(x.from)), col("To", (x) => who(x.to)),
    col("Type", (x) => activityName(x.kind)), ...heard,
    col("Items", (x) => anchor(count(x.events), href("handsets", { radio: x.from.id, sender: x.from.id, recipient: x.to.id, kind: x.kind }),
      { cls: "", aria: `${quantity(x.events, "item")} from ${called(x.from)} to ${called(x.to)}` }), true)] });
}

function handsets(rows, href, who) {
  return table({ label: "Handset activity", rows, columns: [col("Radio", (x) => who(x.who)),
    col("Items", (x) => count(x.events), true), col("Calls", (x) => count(x.calls), true), ...heard,
    col("", (x) => anchor("Timeline", href("handsets", { radio: x.who.id }), { cls: "", aria: `Timeline for ${called(x.who)}` }))] });
}

function affiliations(rows, href, who) {
  return [h("p", { class: "quiet" }, "Latest observed group activity per unit in this selection, not confirmed membership."),
    table({ label: "Observed affiliations", rows, columns: [col("Unit", (x) => who(x.unit)),
      col("Talkgroup", (x) => anchor(called(x.talkgroup), href("groups", { group: x.talkgroup.id }), { cls: "" })), heard[1]] })];
}

function siteCards(sites, ctx, marker) {
  const yesNo = (value) => value == null ? null : value ? "Yes" : "No";
  const channelLink = (hz, system) => anchor(mhz(hz), link("trunked", { tab: "channels", filters: {
    from: ctx.address.filters.from, to: ctx.address.filters.to, freq: hz, system, marker,
  } }), { cls: "" });
  const channels = (list, system) => list.length ? list.flatMap((hz, i) => [i > 0 && ", ", channelLink(hz, system)]) : null;
  return h("ul", { class: "cards" }, sites.map((site) => {
    const title = site.site != null ? `Site ${site.site}` : site.location_area != null ? `Location area ${site.location_area}` : "Site not identified";
    const neighbours = site.neighbours.map((n) => {
      const parts = [n.network != null && `Network ${n.network}`, n.mcc != null && n.mnc != null && `MCC/MNC ${n.mcc}/${n.mnc}`,
        n.location_area != null && `Location area ${n.location_area}`, n.channel != null && `Channel ${n.channel}`,
        n.carrier != null && `Carrier ${n.carrier}`, n.rest_slot != null && `Rest slot ${n.rest_slot}`].filter(Boolean);
      return h("li", {}, `Site ${n.site}`, parts.length ? ` · ${parts.join(" · ")}` : null,
        n.frequency_hz != null && [" · ", channelLink(n.frequency_hz, site.system)]);
    });
    return h("li", { class: "card" }, h("h2", {}, `${site.system} · ${title}`),
      facts([["Variant", site.variant], ["Model", site.model], ["Network", site.network], ["System code", site.system_code],
        ["Colour code", site.colour], ["MCC / MNC", site.mcc != null && site.mnc != null ? `${site.mcc} / ${site.mnc}` : null],
        ["Main carrier number", site.main_carrier], ["Control channels", channels(site.control_hz, site.system)],
        ["Observed rest channels", channels(site.rest_hz, site.system)], ["Rest slot", site.rest_slot],
        ["Heard on", channels(site.observed_hz, site.system)], ["Registration required", yesNo(site.registration_required)],
        ["Registration advertised", yesNo(site.registration)], ["Access restricted", yesNo(site.access_restricted)],
        ["Air interface encryption advertised", yesNo(site.air_interface_encryption)],
        ["Access codes", site.access_codes?.join(", ")], ["Last seen", full(site.last_seen)]].filter(([, v]) => v != null && v !== "")),
      h("h3", {}, "Reported neighbours"), neighbours.length ? h("ul", {}, neighbours) : h("p", { class: "quiet" }, "None reported in this section."),
      h("div", { class: "acts", role: "group", "aria-label": "Source broadcasts" }, site.frames.map((frame) =>
        anchor(frame.type, link("workbench", { filters: { recording: frame.recording, key: frame.key } }), { cls: "btn small" }))));
  }));
}

function topology(ctx, filters) {
  let after;
  let marker = ctx.range.marker;
  const part = region(ctx, {
    label,
    load: (signal) => get("/trunked/sites", { ...filters, ...ctx.range, marker, after }, signal),
    show(page) {
      marker = page.marker;
      ctx.freeze(marker);
      return [h("p", { class: "quiet" }, "Checked broadcasts in this section, not current network state. Channel and slot numbers are not frequencies."),
        page.sites.length ? siteCards(page.sites, ctx, marker) : message("empty", { title: "No site broadcasts found", text: page.after ? "Search further for older broadcasts." : "Try another date range or remove a filter." }),
        page.after && note(`Searched back to ${full(page.searched_back_to)}. `, button("Older broadcasts", () => {
          after = page.after;
          part.reload();
        }, { cls: "small" })),
        after && button("Back to latest broadcasts", () => { after = undefined; part.reload(); }, { cls: "small" })];
    },
  });
  return part;
}

const RANKINGS = { channels, groups, pairs, handsets, affiliations };

// Only export displayed measurement and count columns, not party labels, IDs or links.
const RANK_EXPORTS = {
  channels: ({ freq_hz, system, calls, frames, events, last }) => ({ freq_hz, system, calls, frames, events, last_heard_at: last }),
  pairs: ({ kind, first, last, events }) => ({ type: activityName(kind), first_heard_at: first, last_heard_at: last, events }),
  handsets: ({ events, calls, first, last }) => ({ events, calls, first_heard_at: first, last_heard_at: last }),
  affiliations: ({ last }) => ({ last_heard_at: last }),
};

function rankExport(selected, rows, short) {
  const project = RANK_EXPORTS[selected];
  if (!project) return null;
  const label = TABS.find(([tab]) => tab === selected)[1];
  const range = short ? `Only the ${count(rows.length)} ranked rows shown here` : "Rows shown in this section";
  return tableExport(`trunked-${selected}`, rows.map(project), {
    label: `Export ${label}`, scope: selected === "channels" ? range : `${range}, without identities`,
  });
}

function ranking(ctx, selected, href, filters) {
  let after;
  let marker = ctx.range.marker;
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
        const data = await get("/trunked/summary", { ...filters, ...ctx.range, view: selected, all: all ? "yes" : undefined, after, marker }, signal);
        return data.pending || data.rows?.length || data.events || data.after || after || ctx.section ? data : { state: "empty", title: "No matching trunked activity", text: "Widen the date range or remove a filter." };
      } catch (error) {
        if (!marker) throw error;
        return { failure: error.message };
      }
    },
    show(data) {
      const restart = () => button("Start again", ctx.reload, { cls: "small" });
      if (data.failure) return note(data.failure, " ", restart());
      ctx.freeze(data.marker, after, data.after);
      const partial = data.after || after || ctx.section;
      if (data.after && !data.events) return note("No matches yet. Searched back to ", full(data.searched_back_to),
        ". ", button("Search further", () => move(data.after, data.marker), { cls: "small" }), restart());
      const scope = data.pending ? waiting(data.pending, part.reload) : partial ? note(
        `Counts and ranks cover ${quantity(data.events, "matching item")} in this section only. `,
        data.after ? `Searched back to ${full(data.searched_back_to)}. ` : "",
        data.after && button("Older activity", () => move(data.after, data.marker), { cls: "small" }),
        (after || ctx.section) && restart()) : h("p", { class: "quiet" }, `Whole period · ${quantity(data.events, "matching item")}`);
      if (data.pending && !data.events) return scope;
      if (selected === "overview") return [scope, overview(data, href)];
      if (!data.rows.length) return [scope, message("empty", { title: "No matching entries", text: partial ? "None in this section." : "Widen the date range or remove a filter." })];
      const short = data.rows.length < data.total;
      const noun = { channels: "channel", groups: "talkgroup", pairs: "entry", handsets: "handset", affiliations: "unit" }[selected];
      const total = short ? `Top ${count(data.rows.length)} of ${count(data.total)}`
        : noun === "entry" ? `${count(data.total)} by direction and type` : quantity(data.total, noun);
      const toggle = short ? "Show all" : "Show top 40";
      return [scope, h("div", { class: "controls trunk-rank" }, h("b", {}, total),
        (short || all) && (partial ? button(toggle, () => move(after, data.marker, short), { cls: "small" })
          : anchor(toggle, href(selected, {}, short ? "all" : undefined), { cls: "btn small" }))), RANKINGS[selected](data.rows, href, ctx.who, ctx,
            { ...filters, ...ctx.range, marker: data.marker, before: after || ctx.range.before, through: data.after || ctx.range.through }),
        rankExport(selected, data.rows, short)];
    },
  });
  return part;
}

function itemTable(rows, frames, ctx) {
  const { who } = ctx;
  const grant = (x) => [x.grant_channel != null && `Channel ${x.grant_channel} `,
    x.grant_slot != null && `Slot ${x.grant_slot} `,
    x.possible_call && anchor("Possible voice call", ctx.callLink(x, x.possible_call.key), { cls: "" })];
  const names = (people) => people.flatMap((person, i) => [i > 0 && ", ", who(person)]);
  return table({ label: frames ? "Frames" : "Activity timeline", rows,
    item: (x) => ({ key: x.key, rec: x.recording }), columns: [col("Time", (x) => full(x.t), true),
      col("System", (x) => x.system),
      col(frames ? "Frame type" : "Activity", (x) => h("div", { class: "trunk-activity" },
        frames ? x.frame_type || "Unspecified" : activityName(x.activity), x.encrypted && badge("Encrypted", { icon: "lock" }))),
      col("Channel", (x) => mhz(x.freq_hz), true), col("From", (x) => names(x.from)), col("To", (x) => names(x.to)),
      col("Slot", (x) => x.slot ?? "–", true),
      col(frames ? "Grant" : "Audio or grant", (x) => x.activity === "grant" ? grant(x) : x.kind === "call" &&
        h("div", { class: "trunk-audio" }, playable(x) && button("Play", () => play([x]), { cls: "small" }),
          seconds(x.seconds), x.snippet && h("div", {}, x.snippet))),
      col("Signal", (x) => anchor("Workbench", link("workbench", { filters: { recording: x.recording, key: x.key } }), { cls: "" })),
    ] });
}

function activityRow(row, frames) {
  return {
    heard_at: row.t, system: row.system,
    ...(frames ? { frame_type: row.frame_type || "Unspecified" } : { activity: activityName(row.activity) }),
    encrypted: Boolean(row.encrypted), freq_hz: row.freq_hz, slot: row.slot ?? null,
    grant_channel: row.activity === "grant" ? row.grant_channel ?? null : null,
    grant_slot: row.activity === "grant" ? row.grant_slot ?? null : null,
    ...(!frames && { seconds: row.kind === "call" ? row.seconds ?? null : null }),
  };
}

function activity(view, ctx, selected, href, filters) {
  const frames = selected === "frames";
  const query = { ...filters, ...ctx.range, view: frames ? "frames" : "timeline" };
  if (selected === "scanner" && !query.kind) query.kind = "call";
  let run;
  const part = region(ctx, {
    label,
    async load(signal) {
      try {
        const before = version("arrival");
        return { ...await get("/trunked/items", query, signal), before };
      } catch (error) {
        if (error.code !== "list_expired") throw error;
        return { state: "error", text: error.message, actions: [button("Refresh list", ctx.reload)] };
      }
    },
    show(page) {
      const { marker } = page;
      ctx.freeze(marker);
      const summary = h("div", { class: "trunk-breakdown", "aria-live": "polite" });
      const news = h("div", { class: "trunk-news", "aria-live": "polite" });
      const arrivalText = h("span");
      let checking = false;
      let seen = page.before;
      const finished = h("p", { class: "quiet small", role: "status", tabindex: "-1" });
      const failure = h("div", { role: "alert" });
      const incident = selected === "timeline" ? channelChart(ctx.callLink) : selected === "scanner" ? scanner() : null;
      incident?.append(page.items, page.after);
      const list = itemTable(page.items, frames, ctx);
      const exported = page.items.map((row) => activityRow(row, frames));
      const label = frames ? "frames" : "activity timeline";
      const exportLoaded = () => tableExport(frames ? "trunked-frames" : "trunked-activity", exported, {
        label: `Export ${label}`, scope: "Loaded rows only. Identities and message text are not included.",
      });
      const tools = h("div", {}, exportLoaded());
      let after = page.after;
      let length = page.items.length;
      let timer;
      let running = false;
      const counts = new Map();
      let counted = 0;
      let cursor;
      const countRows = async (event) => {
        const source = event?.currentTarget;
        if (source?.getAttribute("aria-busy") === "true") return;
        if (source) source.setAttribute("aria-busy", "true");
        else summary.replaceChildren(h("p", { class: "quiet" }, "Counting…"));
        const show = (...nodes) => {
          const restore = source === document.activeElement;
          summary.replaceChildren(...nodes);
          if (restore) (summary.querySelector("button") || summary.querySelector("#trunk-total")).focus();
        };
        try {
          const data = await get("/trunked/summary", { ...query, marker, after: cursor }, ctx.signal);
          if (ctx.signal.aborted) return;
          cursor = data.after;
          counted += data.events;
          for (const { label, events } of data.breakdown) counts.set(label, (counts.get(label) || 0) + events);
          const sorted = [...counts].sort(([a, n], [b, m]) => m - n || a.localeCompare(b));
          show(
            h("p", { id: "trunk-total", tabindex: "-1" }, h("b", {}, (cursor || Boolean(data.pending)) && "At least ", quantity(counted, frames ? "frame" : "item")),
              cursor && ` · Counts through ${full(data.searched_back_to)} only. `,
              cursor && button("Count further", countRows, { cls: "small" })),
            data.pending ? waiting(data.pending, ctx.reload) : h("span", { hidden: true }),
            sorted.length ? h("div", { class: "acts", "aria-label": frames ? "Frame type counts" : "Activity counts", role: "group" },
              sorted.map(([type, events]) => {
                const text = `${frames ? type : activityName(type)} (${count(events)})`;
                const name = frames ? "frame" : "activity";
                return one(filters, name) ? badge(text) : anchor(text, href(selected, { [name]: type }), { cls: "btn small" });
              })) : h("span", { hidden: true }));
        } catch (error) {
          if (!ctx.signal.aborted) show(note(error.message, " ", error.code === "list_expired" ? button("Refresh list", ctx.reload)
            : button("Count again", countRows, { cls: "small" })));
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
        seen = version("arrival");
        try {
          const found = await get("/trunked/arrivals", { ...query, marker }, ctx.signal);
          if (!found.count && !news.contains(arrivalText)) news.replaceChildren();
          arrivals(found);
        } catch (error) {
          // Keep checking after a network failure, but an expired marker cannot recover.
          if (error.code === "list_expired") stop();
          if (!ctx.signal.aborted && !news.hasChildNodes()) news.replaceChildren(note("Could not check for new items. ", button("Refresh list", ctx.reload, { cls: "small" })));
        } finally {
          checking = false;
          if (timer && seen !== version("arrival")) poll();
        }
      }
      const stop = () => { timer?.(); timer = undefined; };
      const start = () => {
        if (timer || !view.isConnected) return;
        timer = watchChanges("arrival", poll, 20_000);
        if (seen !== version("arrival")) poll();
      };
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
          const rows = itemTable(found.items, frames, ctx).querySelector("tbody");
          const first = rows.querySelector("button[data-open]");
          tbody.append(...rows.children);
          const wasEmpty = !exported.length;
          exported.push(...found.items.map((row) => activityRow(row, frames)));
          if (wasEmpty && exported.length) tools.append(exportLoaded());
          incident?.append(found.items, found.after);
          length += found.items.length;
          after = found.after;
          arrivals(found.arrivals);
          finished.textContent = after ? `${count(length)} shown · Searched back to ${full(found.searched_back_to)}` : `End of list · ${count(length)} shown`;
          if (document.activeElement === more) (first || finished).focus();
          more.hidden = !after;
          more.textContent = "Show more";
        } catch (error) {
          if (ctx.signal.aborted) return;
          if (frames && error.retry) {
            // Reuse the focused button and the same frozen cursor, not a fresh list.
            more.textContent = "Continue Frames";
            failure.replaceChildren(note(error.message));
          } else failure.replaceChildren(note(error.message, " ", button("Refresh list", ctx.reload, { cls: "small" })));
        } finally {
          running = false;
          more.removeAttribute("aria-busy");
        }
      }
      more.hidden = !after;
      if (after && !length) finished.textContent = `No matches yet. Searched back to ${full(page.searched_back_to)}.`;
      countRows();
      return [ctx.section && note("Showing the selected section only. ", button("Search the whole period", ctx.reload, { cls: "small" })),
        summary, news, incident?.node, tools,
        length || after ? list : message("empty", { title: frames ? "No frames matched" : "No activity matched", text: "Widen the date range or remove a filter." }),
        h("div", { class: "trunk-page" }, more, finished), failure];
    },
  });
  return { ...part, leave: () => run?.stop(), resume: () => run?.start() };
}

function render(view, source) {
  const selected = TABS.find(([tab]) => tab === source.tab)?.[0] || "overview";
  // The marker and cursor pair belong to links into these results, never to editable
  // filters. Keep the incoming bounds separate from any narrower section opened here.
  const { marker, before, through, ...filters } = source.address.filters;
  const range = { marker: marker?.[0], before: before?.[0], through: through?.[0] };
  const shown = { ...range };
  const href = (tab, extra = {}, sort) => link("trunked", { tab, filters: { ...filters, ...shown, ...extra, talkgroup: extra.group ? undefined : filters.talkgroup }, sort });
  const nav = tabs("Trunked radio views", TABS.map(([tab, name]) => [name, href(tab), selected === tab]));
  const ctx = { ...source, address: { ...source.address, filters }, range, section: Boolean(before || through),
    callLink: (x, key) => link("trunked", { ...source.address, item: { key, rec: x.recording } }),
    who(person) {
      // Identity shows the whole period, including control frames. Section markers belong to trunked lists.
      const { from, to } = filters;
      return anchor(called(person), link("identity", { filters: { id: person.id, from, to, routine: "yes" } }), { cls: "" });
    },
    freeze(snapshot, start, end) {
      Object.assign(shown, { marker: snapshot, before: start || range.before, through: end || range.through });
      TABS.forEach(([tab], i) => { nav.children[i].href = href(tab); });
    },
    reload: marker ? () => source.go(link("trunked", { tab: selected, filters }), { replace: true }) : source.reload,
  };
  const apply = (changed) => {
    const url = link("trunked", { tab: selected, filters: changed });
    if (url !== location.hash) ctx.go(url);
  };
  const timeline = (selected === "groups" && one(filters, "group")) || (selected === "handsets" && one(filters, "radio"));
  const chosen = selected === "sites" ? topology(ctx, filters)
    : ["frames", "timeline", "scanner"].includes(selected) || timeline ? activity(view, ctx, selected, href, filters)
      : ranking(ctx, selected, href, filters);
  const title = selected === "groups" ? "Talkgroup timeline" : "Handset timeline";
  view.append(...ctx.head("Follow a system, channel, talkgroup or radio down to the individual frames."),
    nav, h("div", { class: "trunked" }, controls(filters, apply, ctx.signal), timeline && h("h2", {}, title), chosen.node));
  views.set(view, chosen);
  chosen.reload();
}

export default { title: "Trunked radio", styles: true, render,
  leave(view) { views.get(view)?.leave?.(); document.querySelector("dialog[open]")?.close(); },
  resume: (view) => views.get(view)?.resume?.() };

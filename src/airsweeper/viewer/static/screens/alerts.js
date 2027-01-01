// Alerts use the filters of Search and the preview and save sequence of Automatic rules.
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { confirm } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { itemLink, put } from "../core/editing.js";
import { count, mhz } from "../core/format.js";
import { roleName, schemeName, statusName } from "../core/names.js";
import { anchor, button, chip, field, note, tabs } from "../core/parts.js";
import { describe, identityLabel, question } from "../core/results.js";
import { rememberFilters } from "../core/router.js";
import { completeQuery } from "../core/search-complete.js";
import { message, region } from "../core/states.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const here = (tab, filters) => link("alerts", { tab, filters });
const labels = {
  match: "Every matching transmission", group: "A new talkgroup", identity: "A new identifier",
  protocol: "A new protocol", rare: "A rare signal type", word: "A word in a message or transcript",
  pause: "Activity after a pause", similar: "An unknown signal like this",
};
const hints = {
  match: "Use the search conditions below.",
  group: "The first time a group appears anywhere in the archive.",
  identity: "The first time an identifier appears on its system, in any role.",
  protocol: "The first recording of a named protocol in the archive.",
  rare: "A type heard on at most two of the previous 30 UTC days. Gaps in recording can make a type look rare.",
  word: "Match whole words in readable text. Encrypted calls have no searchable speech.",
  pause: "For one full identity, check all its channels. Otherwise check each frequency separately. A gap can include time without a recording.",
  similar: "Use the same family as Unknown signals, including your changes to the group.",
};
const amount = (n) => `${count(n)} ${n === 1 ? "transmission" : "transmissions"}`;
const changed = () => document.dispatchEvent(new Event("alerts-changed"));
const SNOOZE = [[15, "15 minutes"], [360, "6 hours"], [1440, "24 hours"], [10080, "7 days"]];
const SEARCH_KEYS = {
  kinds: "kind", types: "type", checks: "check", receivers: "receiver", recordings: "recording",
  decoders: "decoder", frame_types: "frame", modulations: "modulation", signal_groups: "signal_group",
  roles: "role", tags: "tag", has: "has", from: "from", to: "to", mode: "mode",
  call_visibility: "call_visibility", message_group: "message_group",
};
// Search addresses support these word scopes. Tag and type parameters are exact filters instead.
const WORD_SCOPES = ["text", "said", "note", "name", "place", "correction"];
const LIMITS = { snr_db: "snr", level_db: "level", width_hz: "width", seconds: "length" };
const SIGNS = { low: ">=", above: ">", high: "<", upto: "<=" };

/** Open the stored search scope, not the alert trigger or a reconstruction from its sample rows. */
function searchScope(filter) {
  const filters = Object.create(null);
  const words = [];
  const add = (name, value) => (filters[name] ??= []).push(value);
  const limits = (name, value, unit = "") => {
    for (const [edge, n] of Object.entries(value)) {
      if (!Object.hasOwn(SIGNS, edge) || !/^-?\d+(\.\d+)?$/.test(String(n))) return false;
      words.push(`${name}${SIGNS[edge]}${n}${unit}`);
    }
    return true;
  };
  for (const [key, value] of Object.entries(filter)) {
    if (Object.hasOwn(SEARCH_KEYS, key)) filters[SEARCH_KEYS[key]] = value;
    else if (Object.hasOwn(LIMITS, key)) {
      if (!limits(LIMITS[key], value)) return null;
    } else if (["routine", "encrypted", "historical", "checked_clear"].includes(key)) {
      filters[key] = value ? "yes" : "no";
    } else if (key === "identities") {
      for (const who of value) {
        if (!who.id && who.value.split(":").length === 3) {
          if (who.value.includes('"')) return null;
          words.push(`id:"${who.value}"`);
        } else add("id", who.id || who.value);
      }
    } else if (key === "words") {
      for (const { place, text } of value) {
        if (WORD_SCOPES.includes(place)) add(place, text);
        else if (!place && !text.includes('"')) words.push(`"${text}"`);
        else return null;
      }
    } else if (key === "fields") {
      for (const { name, value: expected } of value) {
        if (typeof expected !== "string") return null; // an address cannot carry a typed field value
        add(`field.${name}`, expected);
      }
    } else if (key === "frequencies") {
      const strict = value.filter((part) => part.above !== undefined || part.upto !== undefined);
      if (strict.length && value.length > 1) return null; // a typed band cannot be joined to address frequencies
      for (const part of value) {
        if (part.hz !== undefined) add("freq", `${part.hz}~${part.tolerance || 0}`);
        else if (strict.includes(part)) {
          if (!limits("freq", part, "Hz")) return null;
        } else {
          const band = `${part.low ?? ""}..${part.high ?? ""}`;
          if (!/^(?:-?\d+(?:\.\d+)?)?\.\.(?:-?\d+(?:\.\d+)?)?$/.test(band)) return null;
          add("freq", band);
        }
      }
    } else return null; // a broader result would be misleading
  }
  if (words.length) filters.q = words.join(" ");
  return (filters.q?.length || 0) <= 2000 && Object.keys(filters).length ? link("search", { filters }) : null;
}

function examples({ items, count: total }, when) {
  // Identity firsts arrive as a scheme, a space and the full value. Protocol firsts are plain text.
  const first = (text) => ["group", "identity"].includes(when)
    ? text.replace(/^([^ ]+) /, (_, scheme) => `${schemeName(scheme)} `) : text;
  return h("div", {}, total > items.length && h("p", { class: "quiet small" }, `Showing ${items.length} examples`),
    h("ul", { class: "plain alert-items" }, items.map((item) => h("li", {},
      anchor(full(item.t), itemLink(item), { cls: "" }),
      h("span", {}, item.first.map(first).join(", ") || item.type || item.kind), h("span", { class: "quiet num" }, mhz(item.freq_hz))))));
}

function conditions(filter) {
  const values = (key, value) => {
    if (key === "roles") return roleName(value);
    if (key === "identities" && value.id) return identityLabel(value.id);
    if (value.name === "status" && !/^\d+$/.test(value.value)) return statusName(value.value);
    if (typeof value !== "object") return String(value);
    if (value.hz) return [mhz(value.hz), value.tolerance && `± ${value.tolerance} Hz`].filter(Boolean).join(" ");
    if (value.text) return [value.place, value.text].filter(Boolean).join(" · ");
    if (value.name) return `${value.name} = ${value.value}`;
    if (value.id || value.value) return value.id || value.value;
    const signs = { low: "≥", above: ">", high: "<", upto: "≤" };
    return Object.entries(value).map(([key, v]) => `${signs[key] || key} ${v}`).join(" ");
  };
  return Object.entries(filter).map(([key, parts]) =>
    h("p", { class: "small" }, key.replaceAll("_", " "), " · ", [parts].flat().map((value) => values(key, value)).join(", ")));
}

function inbox(ctx, data, reload) {
  const { alerts, loading, writable, delivery } = data;
  const enabled = alerts.filter((a) => a.enabled);
  const lists = {
    unread: enabled.filter((a) => a.unread), seen: enabled.filter((a) => a.seen),
    on: enabled, off: alerts.filter((a) => !a.enabled),
  };
  const tab = Object.hasOwn(lists, ctx.tab) ? ctx.tab : "unread";
  const views = { unread: "Unread", seen: "Seen", on: "Rules on", off: "Off" };
  let working = false;
  async function update(path, values, method = "POST") {
    if (working) return;
    working = true;
    try {
      await send(method, path, values);
      changed();
      await reload();
    } catch (error) {
      toast(error.message);
      if (error.status === 409) await reload();
    } finally {
      working = false;
    }
  }
  async function markAll({ currentTarget }) {
    if (working) return;
    working = true;
    currentTarget.disabled = true;
    let failed = 0;
    try {
      for (const { id, unread } of lists.unread) {
        if (ctx.signal.aborted) break;
        try { await send("POST", `/alerts/${id}/seen`, { marker: unread.marker }); }
        catch { failed++; } // keep newer matches unread; never fetch a replacement marker to retry
      }
      changed();
      if (failed) toast(`${count(failed)} alerts could not be marked seen. Check the refreshed inbox.`);
      await reload();
    } finally {
      working = false;
      currentTarget.disabled = false;
    }
  }
  function entry(alert) {
    const { id, name, when, word, minutes, group, listed } = alert;
    const batch = tab === "unread" || tab === "seen" ? alert[tab] : null;
    const path = `/alerts/${id}`;
    const remove = () => confirm({ title: "Remove this alert?", action: "Remove alert",
      text: `Forget the matches for ${name}.${listed ? " You will still follow it." : ""}`,
      onConfirm: () => update(path, {}, "DELETE"),
    });
    const description = [labels[when], word, minutes && `${minutes} min`].filter(Boolean).join(" · ");
    const search = searchScope(alert.filter);
    const snooze = (minutes) => update(`${path}/snooze`, { minutes, revision: alert.revision });
    return h("section", { class: "card alert-row", "data-key": id },
      h("div", { class: "acts" }, h("h2", { class: "grow" }, name), batch && h("b", { class: "num" }, amount(batch.count)),
        tab === "unread" && writable && button("Mark seen", () => update(`${path}/seen`, { marker: batch.marker }), { cls: "small" }),
        writable && anchor("Edit alert", here("edit", { id }), { cls: "btn small" }),
        writable && alert.enabled && [button(alert.snoozed_until ? "Resume now" : "Snooze for 1 hour",
          () => snooze(alert.snoozed_until ? 0 : 60), { cls: "small" }),
          h("details", {}, h("summary", {}, "Snooze"), h("div", { class: "acts" },
            SNOOZE.map(([minutes, title]) => button(`Snooze for ${title}`, () => snooze(minutes), { cls: "small" }))))],
        writable && (alert.enabled ? button("Turn off", () => update(`${path}/off`, {}), { cls: "small" })
          : anchor("Turn on", here("follow", { id }), { cls: "btn small" }))),
      h("p", { class: "quiet" }, description),
      alert.snoozed_until && note(`Snoozed until ${full(alert.snoozed_until)}. Matches during this time are skipped.`),
      batch && examples(batch, when),
      h("details", {}, h("summary", {}, "Rule details"), h("p", {}, hints[when]),
        group && anchor("Open group", link("unknown", { filters: { group } }), { cls: "" }),
        conditions(alert.filter),
        !search && Object.keys(alert.filter).length > 0 && h("p", { class: "quiet small" }, "This search cannot be opened without changing its conditions."),
        h("div", { class: "acts" }, search && anchor("Open in Search", search, { cls: "btn small", icon: "search" }),
          listed && anchor("Open follow", link("following", { filters: { id } }), { cls: "btn small" }),
          writable && button("Remove alert", remove, { cls: "small" }))));
  }
  const empty = { unread: "No unread alerts", seen: "Nothing marked seen", on: "No active rules", off: "No alerts turned off" };
  const nav = tabs("Alerts", Object.entries(views).map(([key, label]) => [`${label} (${lists[key].length})`, here(key), tab === key]));
  const rows = h("div");
  const found = h("p", { class: "quiet small", role: "status" });
  const filters = h("form", { class: "card controls", on: { input: draw, submit: (e) => { e.preventDefault(); draw(); } } },
    field("Find alerts", { name: "q", type: "search", value: ctx.filters.q?.[0] }),
    field("Sort alerts", { name: "order", value: ctx.filters.order?.[0], options: [
      ["", "Default"], ["name", "Name"], ["unread", "Most unread"], ["snoozed", "Snoozed until"]] }), found);
  function draw() {
    const { q, order } = Object.fromEntries(new FormData(filters));
    const state = { q, order };
    rememberFilters(ctx, state);
    [...nav.querySelectorAll("a")].forEach((a, i) => { a.href = here(Object.keys(views)[i], state); });
    const text = q.trim().toLowerCase();
    const matches = lists[tab].filter((alert) => [alert.name, labels[alert.when], alert.word].join(" ").toLowerCase().includes(text));
    if (order) matches.sort((a, b) => (order === "unread" ? (b.unread?.count || 0) - (a.unread?.count || 0)
      : order === "snoozed" ? (a.snoozed_until || "~").localeCompare(b.snoozed_until || "~") : 0)
      || a.name.localeCompare(b.name));
    found.textContent = text ? `${count(matches.length)} matching rules` : "";
    rows.replaceChildren(...(matches.length ? matches.map(entry) : [message("empty", { title: text ? "No matching alerts" : empty[tab],
      text: text ? "Try another name or rule type." : alerts.length ? "Each rule holds its unread matches and the last summary you marked seen." : "Start with a search, an item or a new alert rule.",
      actions: [anchor("Search", link("search")), anchor("Following", link("following"))] })]));
  }
  draw();
  return h("div", { class: "alerts" },
    nav, filters,
    delivery && h("div", { class: "acts" },
      h("span", {}, `Local delivery: ${delivery.targets} configured · ${delivery.queued} queued · ${delivery.retrying} retrying`),
      button("Test delivery", () => update("/alerts/test", {}), { cls: "small" })),
    !writable && note("Editing is not set up on this viewer."),
    writable && tab === "unread" && lists.unread.length > 0 && h("div", { class: "acts" },
      button("Mark all seen", markAll)),
    loading && note("Recordings are still being checked. Refresh to see later matches."), rows);
}

function sources(item) {
  const list = [];
  if (!item) return list;
  const type = item.source.find((part) => part.name === "type")?.value;
  const freq = item.heard.find((part) => part.name === "freq_hz")?.value;
  const routine = item.kind === "frame" ? { routine: ["yes"] } : {};
  for (const who of item.identities) {
    list.push({ label: `${who.name || who.value} · ${roleName(who.role, who.scheme)}`, filters: { id: [who.id], ...routine } });
  }
  if (freq) list.push({ label: mhz(freq), filters: { freq: [String(freq)], ...routine } });
  if (type) list.push({ label: item.type, filters: { type: [type], ...routine } });
  if (!list.length) list.push({ label: item.kind, filters: { kind: [item.kind] } });
  return list;
}

function editor(ctx, data, item) {
  const source = sources(item);
  const follow = ctx.tab === "follow" && ctx.filters.id?.[0];
  const old = follow && data.alerts.find((a) => a.id === follow);
  if (old?.enabled) return note("This follow already has an alert. ", anchor("Manage alerts", here("on")));
  const edit = ctx.tab === "edit" ? data.alerts.find((a) => a.id === ctx.filters.id?.[0]) : null;
  if (ctx.tab === "edit" && !edit) return note("This alert is no longer available.");
  const group = edit?.group || (ctx.tab === "family" && ctx.filters.group?.[0]);
  const similar = group || item?.source.some((part) => part.name === "type" && part.value === "unknown");
  const filters = structuredClone(ctx.tab === "new" ? ctx.filters : {});
  const meaning = filters.mode?.includes("meaning");
  if (meaning) delete filters.mode;
  const defaultWhen = edit?.when || old?.when || (similar ? "similar" : follow || item || Object.keys(filters).length ? "match" : "group");
  const input = field("Alert name", { name: "name", required: true, maxlength: 120, value: edit?.name || source[0]?.label || (group ? "Similar signals" : "") });
  const select = field("Tell me about", { name: "when", options: Object.entries(labels).filter(([key]) => key !== "similar" || similar),
    value: defaultWhen });
  const target = field("Match this item by", { name: "target", options: source.map((s, i) => [i, s.label]), value: 0 });
  const word = field("Word or phrase", { name: "word", maxlength: 500, value: edit?.word || "" });
  const pause = field("Pause in minutes", { name: "minutes", type: "number", min: 1, max: 525600, value: edit?.minutes || 60 });
  const explain = h("p", { class: "small quiet" });
  const chips = h("div", { class: "acts" });
  const status = h("p", { role: "status", class: "quiet" });
  const output = h("div", { class: "card alert-preview" });
  const save = button("Save alert", commit, { cls: "main", disabled: true });
  const controls = h("fieldset", {}, h("h2", {}, edit ? "Edit alert" : old ? `Turn on ${old.name}` : data.followName ? `Alert for ${data.followName}` : "Create alert"),
    data.loading && note("The worker is still checking recordings. More matches can appear as indexing finishes."),
    !follow && !edit?.listed && input, old ? h("p", {}, labels[old.when]) : select, explain,
    item && target, !old && [word, pause],
    edit && [edit.listed && note(`Following sets the name and search for ${edit.name}.`),
      conditions(edit.filter), !edit.listed && [
        h("label", {}, h("input", { type: "checkbox", name: "replace" }), " Replace the saved search"),
        field("New search conditions", { name: "replacement", disabled: true })]],
    !edit && !follow && !group && [meaning && note("Meaning searches need your permission each time. This preview uses your exact words and filters locally."),
      field("Search conditions", { name: "q", value: filters.q?.join(" "), placeholder: "Optional words or search filters" }), chips,
      (filters.to || filters.recording) && note("Dates and recording filters can exclude new results. Remove them to keep watching.")],
    h("div", { class: "acts" }, button("Preview", preview), save, anchor("Cancel", here())), status);
  if (item) {
    const name = input.querySelector("input");
    const by = target.querySelector("select");
    let suggestion = name.value;
    by.addEventListener("change", () => {
      if (name.value === suggestion) name.value = suggestion = source[Number(by.value)].label;
    });
  }
  const form = h("form", { class: "card", on: { input: reset, change: reset, submit: (e) => { e.preventDefault(); preview(); } } }, controls);
  for (const name of ["q", "replacement"]) {
    if (form.elements[name]) completeQuery(form.elements[name], ctx.signal);
  }
  let version = 0;
  let approved;
  function reset() {
    version++;
    approved = null;
    save.disabled = true;
    const when = old?.when || select.querySelector("select").value;
    if (form.elements.replace) form.elements.replacement.disabled = !form.elements.replace.checked;
    explain.textContent = hints[when];
    word.hidden = when !== "word";
    pause.hidden = when !== "pause";
    target.hidden = when === "similar";
    word.querySelector("input").required = !word.hidden;
    word.querySelector("input").disabled = word.hidden;
    pause.querySelector("input").disabled = pause.hidden;
    output.replaceChildren(h("h2", {}, "Past matches"), h("p", { class: "quiet" }, "Preview this rule to see the count and a few examples. Only new matches will raise an alert."));
    status.textContent = "";
  }
  function drawChips() {
    chips.replaceChildren();
    for (const [key, values] of Object.entries(filters)) {
      if (key === "q") continue;
      values.forEach((value, index) => chips.append(chip(describe(key, value), { remove: () => {
        values.splice(index, 1);
        if (!values.length) delete filters[key];
        drawChips();
        reset();
        (chips.querySelector("button") || form.elements.q).focus();
      } })));
    }
  }
  function draft() {
    if (old) return { follow };
    const { name, when, q, word, minutes, target } = Object.fromEntries(new FormData(form));
    const extra = when === "pause" ? { minutes: Number(minutes) } : when === "word" ? { word }
      : when === "similar" ? group ? { group } : { source: { key: item.key, recording: item.recording } } : {};
    if (edit) {
      const changes = { edit: edit.id, revision: edit.revision, when, ...extra };
      if (edit.listed) return changes;
      const search = form.elements.replace.checked ? question({ q: form.elements.replacement.value }) : { filter: edit.filter };
      return { ...changes, name, search };
    }
    if (follow) return { follow, when, ...extra };
    const scope = item && when !== "similar" ? source[Number(target)].filters : filters;
    return { name, when, ...extra, search: question({ ...scope, q }) };
  }
  async function preview() {
    reset();
    if (!form.reportValidity()) return;
    const mine = version;
    status.textContent = "Checking past matches…";
    try {
      const request = draft();
      const result = await put("/alerts/preview", request);
      if (mine !== version) return;
      approved = { ...request, token: result.token };
      output.replaceChildren(h("h2", {}, `Past matches · ${amount(result.count)}`), examples(result, request.when || old?.when),
        h("p", { class: "quiet" }, "Only new matches will raise an alert."));
      status.textContent = "Ready to save.";
      save.disabled = false;
    } catch (error) {
      if (mine === version) status.textContent = error.message;
    }
  }
  async function commit() {
    if (!approved || controls.disabled) return;
    controls.disabled = true;
    status.textContent = "Checking and saving…";
    try {
      await put("/alerts/save", approved);
      changed();
      if (form.isConnected) ctx.go(here(edit && !edit.enabled ? "off" : "on"), { replace: true });
      toast(edit ? "Alert saved." : "Alert is on.");
    } catch (error) {
      reset();
      status.textContent = error.message;
    } finally {
      controls.disabled = false;
    }
  }
  drawChips();
  reset();
  return h("div", { class: "alert-editor" }, form, output);
}

export default {
  title: "Alerts",
  styles: true,
  render(view, ctx) {
    const creating = ["new", "source", "family", "follow", "edit"].includes(ctx.tab);
    const list = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
      async load(signal) {
        const data = await get("/alerts", {}, signal);
        if (ctx.tab === "source") {
          const key = ctx.filters.key?.[0];
          if (!key || !ctx.filters.recording?.[0]) throw new Error("Choose an item to start with.");
          data.item = await get(`/items/${encodeURIComponent(key)}`, { recording: ctx.filters.recording }, signal);
        }
        if (ctx.tab === "follow") {
          const { follows } = await get("/follows", {}, signal);
          data.followName = follows.find((one) => one.id === ctx.filters.id?.[0])?.name;
        }
        return data;
      },
      show(data) {
        if (creating) return data.writable ? editor(ctx, data, data.item) : note("Editing is not set up on this viewer.");
        changed();
        return inbox(ctx, data, list.reload);
      },
    });
    view.refreshAlerts = list.reload;
    view.append(...ctx.head("One summary per rule, shared across your browsers.", creating ? anchor("All alerts", here()) :
      h("div", { class: "acts" }, button("Refresh", list.reload), anchor("New alert", here("new"), { cls: "btn main", icon: "plus" }))), list.node);
    list.reload();
  },
  resume: (view) => view.refreshAlerts(),
};

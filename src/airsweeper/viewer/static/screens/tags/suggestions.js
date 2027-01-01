// A short list first. Only the selected subject needs its evidence and alternatives.
import { get } from "../../core/api.js";
import { confirm, edit } from "../../core/dialog.js";
import { h } from "../../core/dom.js";
import { edited, itemLink, notice, put } from "../../core/editing.js";
import { redraw } from "../../core/focus.js";
import { count } from "../../core/format.js";
import { anchor, button, field } from "../../core/parts.js";
import { rememberFilters } from "../../core/router.js";
import { path, possible, target } from "../../core/suggestions.js";
import { full } from "../../core/time.js";
import { toast } from "../../core/toast.js";

const places = new WeakMap();
const source = (one) => `${one.source} · ${one.version}`;
const clamp = (i, rows) => Math.max(0, Math.min(i, rows.length - 1));

function reasons(title, list) {
  return h("div", {}, h("h3", {}, title), h("ul", {}, list.map((reason) => h("li", {}, reason))));
}

function recent(subject, signal) {
  if (!subject.startsWith("channel:")) return null;
  const results = h("div", { "aria-live": "polite" });
  let loaded = false;
  return h("details", { on: { toggle: async ({ currentTarget }) => {
    if (!currentTarget.open || loaded || signal.aborted) return;
    loaded = true;
    results.textContent = "Loading calls…";
    try {
      const { calls } = await get(`${path}/preview`, { subject }, signal);
      if (signal.aborted) return;
      results.replaceChildren(calls.length ? h("ul", {}, calls.map((call) => h("li", {},
        h("time", { datetime: call.t }, anchor(full(call.t), itemLink(call), { cls: "" })),
        h("p", {}, call.withheld ? "Transcript withheld." : call.text || "No transcript to show."))))
        : h("p", { class: "quiet" }, "No calls found in the recent sample on this channel."));
    } catch (error) {
      loaded = false;
      if (!signal.aborted) results.textContent = `${error.message} Close and reopen this preview to try again.`;
    }
  } } }, h("summary", {}, "Recent calls on this channel"), results);
}

export function review(ctx, signal, reply) {
  const requested = ctx.address.filters.review?.[0];
  const previous = places.get(ctx);
  const place = previous || { index: 0, subject: requested, filters: {} };
  places.set(ctx, place);
  const area = h("div");
  const problem = h("p", { class: "problem", role: "alert", hidden: true });
  const apply = h("button", { class: "btn", type: "submit" }, "Filter suggestions");
  const form = h("form", { class: "acts", on: { submit: (event) => {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    load({ source: values.get("source").trim(), support: values.get("support") }, true);
  } } },
  field("Evidence source", { name: "source", maxlength: 200, value: place.filters.source }),
  field("Support level", { name: "support", value: place.filters.support,
    options: [["", "All support levels"], ["name", "Can be used as a name"], ["context", "Background only"]] }), apply);
  let active;

  function draw(found, filters, focus) {
    active?.abort();
    active = new AbortController();
    const live = AbortSignal.any([signal, active.signal]);
    redraw(() => area.replaceChildren(queue(ctx, live, found, place, filters, !previous && requested && !focus)));
    if (focus && form.contains(document.activeElement)) area.querySelector("#review-current")?.focus();
  }

  async function load(filters, focus) {
    if (apply.hasAttribute("aria-disabled")) return;
    area.inert = true;
    apply.setAttribute("aria-disabled", "true");
    problem.hidden = true;
    try {
      const found = filters.source || filters.support ? await get(path, filters, signal) : reply;
      if (signal.aborted) return;
      place.filters = filters;
      area.inert = false;
      draw(found, filters, focus);
    } catch (error) {
      if (!signal.aborted) {
        problem.textContent = error.message;
        problem.hidden = false;
      }
    } finally {
      area.inert = false;
      apply.removeAttribute("aria-disabled");
    }
  }

  if (place.filters.source || place.filters.support) {
    area.textContent = "Loading suggestions…";
    load(place.filters, false);
  } else draw(reply, {}, false);
  return h("section", { class: "review-names" }, form, problem, area);
}

function queue(ctx, signal, { suggestions: rows, writable, more }, place, filters, requested) {
  const filtered = filters.source || filters.support;
  if (!rows.length) return h("p", { class: "quiet", tabindex: "-1", id: "review-current" },
    filtered ? "No open suggestions match these filters." : "No open suggestions.");
  const found = rows.findIndex((row) => row.subject === place.subject);
  const detail = h("div", { class: "review-detail", "aria-live": "polite" });
  const list = h("ul", { class: "review-list", "aria-label": "Open suggestions" });
  let request;
  let choices = [];
  let at = 0;
  let saving = false;
  let partial = false;
  let preview = null;
  const activity = ({ uses, frames }) => !uses && frames
    ? `${count(frames)} ${frames === 1 ? "frame" : "frames"}`
    : `${count(uses)} ${uses === 1 ? "use" : "uses"}`;
  const buttons = rows.map((row, i) => {
    const label = target(row.subject).label;
    const item = h("button", { type: "button", tabindex: "-1", on: { click: () => choose(i) } },
      h("span", {}, h("strong", {}, label), h("span", { class: "quiet small num" }, activity(row))),
      h("span", {}, possible(row.possible), row.count > 1 && h("span", { class: "quiet small" }, `+${row.count - 1}`)));
    list.append(h("li", {}, item));
    return item;
  });

  async function decide(action, value) {
    if (saving) return;
    saving = true;
    try {
      const reply = await put(`${path}/${choices[at].id}`, { action, value });
      if (action === "accept") notice(reply);
      else toast("Refused. The same evidence will stay hidden.");
      edited();
    } catch (error) {
      saving = false;
      throw error;
    }
  }

  function refuseShown() {
    if (saving || !writable || choices.length < 2) return;
    const ids = choices.map((one) => one.id);
    confirm({
      title: "Refuse shown candidates?",
      text: `Refuse ${count(ids.length)} shown candidates for this target. The same evidence will stay hidden after another import. No name will change.`,
      action: "Refuse candidates",
      onConfirm: async () => {
        saving = true;
        try {
          const { refused } = await put(`${path}/refuse`, { ids });
          toast(`Refused ${count(refused)} candidates.`);
          edited();
        } catch (error) {
          saving = false;
          throw error;
        }
      },
    });
  }

  function amend() {
    if (saving || !writable || !choices[at] || choices[at].context_only) return;
    buttons[place.index].focus();
    edit({
      title: `Name ${target(place.subject).label}`,
      body: field("Name", { name: "name", required: true, value: choices[at].name, maxlength: 120 }),
      onSave: ({ name }) => decide("accept", name.trim()),
    });
  }

  function show(index) {
    if (!choices.length || saving) return;
    at = clamp(index, choices);
    const one = choices[at];
    const who = target(place.subject);
    const act = (action) => () => {
      buttons[place.index].focus();
      decide(action).catch((error) => {
        if (!signal.aborted) detail.append(h("p", { class: "problem", role: "alert" }, error.message, " ",
          button("Refresh", edited, { cls: "link" })));
      });
    };
    const others = choices.flatMap((alt, i) => i === at ? [] : [h("li", {},
      button(possible(alt.name), () => { buttons[place.index].focus(); show(i); }, { cls: "link" }),
      h("span", { class: "small quiet" }, source(alt)))]);
    detail.replaceChildren(
      h("div", { class: "acts" }, anchor(who.label, who.href, { cls: "" }),
        h("span", { class: "quiet small" }, `${at + 1} of ${count(choices.length)}`)),
      h("h2", {}, possible(one.name)),
      h("p", { class: "quiet small" }, source(one), one.imported_at && [" · Imported ",
        h("time", { datetime: one.imported_at }, full(one.imported_at))]),
      h("div", { class: "review-reasons" }, reasons("For", one.for), reasons("Against", one.against)),
      h("p", { class: "quiet small" }, one.context_only ? "Background only. This cannot be used as a name." :
        place.subject.startsWith("channel:") ? "Names this channel only." : "Names this identity on every channel where it appears."),
      writable ? h("div", { class: "acts" },
        !one.context_only && button("Accept", act("accept"), { cls: "main" }),
        !one.context_only && button("Edit", amend),
        button("Refuse", act("refuse"), { id: "refuse-name" }),
        choices.length > 1 && button("Refuse shown candidates", refuseShown))
        : h("p", { class: "quiet" }, "This viewer is read-only."),
      ...(partial ? [h("p", { class: "quiet small" }, "Only the first candidates are shown. Refine the filters to see fewer.")] : []),
      ...(preview ? [preview] : []),
      ...(others.length ? [h("h3", {}, "Other candidates"), h("ul", { class: "review-others" }, others)] : []),
    );
  }

  async function choose(i, focus = true) {
    if (saving) return;
    const next = clamp(i, rows);
    for (const b of new Set([buttons[place.index], buttons[next]])) {
      if (!b) continue;
      b.tabIndex = b === buttons[next] ? 0 : -1;
      b.setAttribute("aria-pressed", String(b.tabIndex === 0));
      b.id = b.tabIndex === 0 ? "review-current" : "";
    }
    place.index = next;
    place.subject = rows[next].subject;
    if (focus) buttons[next].focus();
    // On reload the list is still detached. Wait for layout before restoring its scroll position.
    if (!focus) requestAnimationFrame(() => {
      if (list.isConnected && place.index === next) list.scrollTop = buttons[next].offsetTop - list.clientHeight / 2;
    });
    if (focus || ctx.address.filters.review) rememberFilters(ctx, { review: place.subject });
    request?.abort();
    request = new AbortController();
    const active = AbortSignal.any([signal, request.signal]);
    choices = [];
    at = 0;
    preview = recent(place.subject, active);
    detail.replaceChildren("Loading evidence…");
    try {
      const reply = await get(path, { ...filters, subject: place.subject, review: "yes" }, active);
      if (active.aborted) return;
      choices = reply.suggestions[0]?.candidates || [];
      partial = reply.more;
      if (choices.length) show(at);
      else detail.replaceChildren("This suggestion has closed. ", button("Refresh", edited));
    } catch (error) {
      if (!active.aborted) detail.replaceChildren(error.message, " ", button("Try again", () => choose(next)));
    }
  }

  list.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
    const move = { __proto__: null, ArrowDown: 1, ArrowUp: -1, j: 1, k: -1, Home: -rows.length, End: rows.length }[event.key];
    if (move) choose(place.index + move);
    else if (event.key === "ArrowRight" || event.key === "ArrowLeft") show(at + (event.key === "ArrowRight" ? 1 : -1));
    else if (event.key === "Enter") amend();
    else if (event.key === "r") detail.querySelector("#refuse-name")?.focus();
    else return;
    event.preventDefault();
  });
  choose(found < 0 ? place.index : found, false);
  return h("div", {},
    requested && found < 0 && h("p", { class: "note-box" }, "That suggestion is no longer open. Showing the busiest remaining target."),
    h("h2", {}, `Open suggestions (${count(rows.length)}${more ? "+" : ""})`),
    more && h("p", { class: "quiet small" }, "Only the busiest matching targets are shown. Refine the filters to see fewer."),
    h("p", { class: "quiet small" }, "Busiest first by calls and messages at import. ↑ ↓ move through the list. ← → compare candidates.",
      writable && " Enter edits a name. R moves to Refuse."),
    h("div", { class: "card review-grid" }, list, detail));
}

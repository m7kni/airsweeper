// A short list first. Only the selected subject needs its evidence and alternatives.
import { get } from "../../core/api.js";
import { edit } from "../../core/dialog.js";
import { h } from "../../core/dom.js";
import { edited, notice, put } from "../../core/editing.js";
import { count } from "../../core/format.js";
import { anchor, button, field } from "../../core/parts.js";
import { rememberFilters } from "../../core/router.js";
import { path, possible, target } from "../../core/suggestions.js";
import { toast } from "../../core/toast.js";

const places = new WeakMap();
const source = (one) => `${one.source} · ${one.version}`;
const clamp = (i, rows) => Math.max(0, Math.min(i, rows.length - 1));

function reasons(title, list) {
  return h("div", {}, h("h3", {}, title), h("ul", {}, list.map((reason) => h("li", {}, reason))));
}

export function review(ctx, signal, { suggestions: rows, writable }) {
  if (!rows.length) return h("p", { class: "quiet", tabindex: "-1", id: "review-current" }, "No open suggestions.");
  const requested = ctx.address.filters.review?.[0];
  const previous = places.get(ctx);
  const place = previous || { index: 0, subject: requested };
  places.set(ctx, place);
  const found = rows.findIndex((row) => row.subject === place.subject);
  const detail = h("div", { class: "review-detail", "aria-live": "polite" });
  const list = h("ul", { class: "review-list", "aria-label": "Open suggestions" });
  let request;
  let choices = [];
  let at = 0;
  let saving = false;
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
      h("p", { class: "quiet small" }, source(one)),
      h("div", { class: "review-reasons" }, reasons("For", one.for), reasons("Against", one.against)),
      h("p", { class: "quiet small" }, one.context_only ? "Background only. This cannot be used as a name." :
        place.subject.startsWith("channel:") ? "Names this channel only." : "Names this identity on every channel where it appears."),
      writable ? h("div", { class: "acts" },
        !one.context_only && button("Accept", act("accept"), { cls: "main" }),
        !one.context_only && button("Edit", amend),
        button("Refuse", act("refuse"), { id: "refuse-name" }))
        : h("p", { class: "quiet" }, "This viewer is read-only."),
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
    detail.replaceChildren("Loading evidence…");
    try {
      const reply = await get(path, { subject: place.subject }, active);
      if (active.aborted) return;
      choices = reply.suggestions[0]?.candidates || [];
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
  return h("section", { class: "review-names" },
    !previous && requested && found < 0 && h("p", { class: "note-box" }, "That suggestion is no longer open. Showing the busiest remaining target."),
    h("h2", {}, `Open suggestions (${count(rows.length)})`),
    h("p", { class: "quiet small" }, "Busiest first by calls and messages at import. ↑ ↓ move through the list. ← → compare candidates.",
      writable && " Enter edits a name. R moves to Refuse."),
    h("div", { class: "card review-grid" }, list, detail));
}

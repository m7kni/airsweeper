// Tags, names, corrections and their history. Automatic rules have their own screen.
import { follow } from "../actions/follow.js";
import { link, savedSearchLink } from "../core/address.js";
import { get, send } from "../core/api.js";
import { confirm, edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { askName, edited, editEvents, historyLink, itemLink, notice, publicItem, put, turn } from "../core/editing.js";
import { redraw } from "../core/focus.js";
import { count, mhz } from "../core/format.js";
import { schemeName } from "../core/names.js";
import { anchor, button, chip, exactIdentity, field, fieldErrors } from "../core/parts.js";
import { message } from "../core/states.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";
import { path as suggestions, target } from "../core/suggestions.js";
import { review as reviewNames } from "./tags/suggestions.js";

const labels = { __proto__: null, tag: "Tag", name: "Name", note: "Note", correction: "Correction", favourite: "Favourite", link: "Link", saved_search: "Saved search", bookmark: "Bookmark", catalogue: "Catalogue entry", collection: "Collection" };
const plural = (n, word) => `${count(n)} ${word}${n === 1 ? "" : "s"}`;
const small = { cls: "small" };
const table = (title, columns, rows) => h("div", { class: "card edit-table" },
  h("table", { "aria-label": title },
    h("thead", {}, h("tr", {}, columns.map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, rows.map((cells) => h("tr", {}, cells.map((cell) => h("td", {}, cell)))))));
const empty = (title, text) => message("empty", { title, text });
const when = ({ t, freq_hz }) => `${full(t)}, ${mhz(freq_hz)}`;
const savedLink = (id) => link("tags", { tab: "saved", filters: { saved: id } });
const part = (id, key, text) => anchor(text, historyLink(id), { cls: "btn small", aria: `${text}: ${key}` });

async function tags(_, signal) {
  const { tags: list, writable } = await get("/edits/tags", {}, signal);
  function manage(one, action) {
    const path = `/edits/tags/${one.id}`;
    const label = { rename: "Rename tag", merge: "Merge tags", delete: "Delete tag" }[action];
    async function preview(values, dialog) {
      const draft = { action, ...values };
      const result = await put(`${path}/preview`, draft);
      if (signal.aborted || (dialog && !dialog.open)) return;
      if (result.old !== one.name || (draft.target && list.find((t) => t.id === draft.target)?.name !== result.new)) {
        throw new Error("A tag was renamed. Refresh before continuing.");
      }
      const title = action === "delete" ? `Delete ${one.name}?`
        : action === "merge" ? `Merge ${one.name} into ${result.new}?` : `Rename ${one.name} to ${result.new}?`;
      const text = `This affects ${plural(result.items, "item")} and ${plural(result.references, "saved reference")}. `
        + "History keeps a record, but you cannot undo this change. Check any export settings that use tag names.";
      const ask = () => {
        if (signal.aborted) return;
        confirm({ title, text, action: label, onConfirm: async () => {
          try {
            await put(`${path}/save`, { ...draft, token: result.token });
          } finally { edited(); }
        } });
      };
      if (dialog) dialog.addEventListener("close", ask, { once: true });
      else ask();
    }
    if (action === "delete") {
      preview({}).catch((error) => toast(error.message));
      return;
    }
    const body = action === "rename" ? field("New name", { name: "name", value: one.name, required: true, maxlength: 120 })
      : field("Merge into", { name: "target", options: list.filter((t) => t.id !== one.id).map((t) => [t.id, t.name]) });
    const dialog = edit({ title: `${label}: ${one.name}`, body, save: "Preview", onSave: (values) => preview(values, dialog) });
  }
  return list.length ? h("ul", { class: "plain card edit-list" }, list.map((one) => h("li", {},
    chip(one.name, { href: link("search", { filters: { tag: one.name, routine: "yes" } }) }),
    h("span", { class: "quiet" }, plural(one.items, "item")),
    writable && h("div", { class: "acts" },
      button("Rename", () => manage(one, "rename"), { ...small, aria: `Rename ${one.name}` }),
      list.length > 1 && button("Merge", () => manage(one, "merge"), { ...small, aria: `Merge ${one.name}` }),
      button("Delete", () => manage(one, "delete"), { ...small, aria: `Delete ${one.name}` })))))
    : empty("No tags yet", "Open an item and press T, or tag a list of results.");
}

async function names(ctx, signal) {
  const [{ names: list }, suggestionsReply] = await Promise.all([get("/edits/names", {}, signal), get(suggestions, {}, signal)]);
  if (signal.aborted) return null;
  const queue = reviewNames(ctx, signal, suggestionsReply);
  const saved = list.length ? table("Names", ["Name", "Identity", "Kind", ""], list.map((who) => {
    const channel = who.scheme === "channel" && who.network && /^\d+$/.test(who.value);
    const subject = channel ? target(who.id) : null;
    const kind = schemeName(who.scheme);
    return [
      who.name,
      subject ? anchor(subject.label, subject.href, { cls: "" }) :
        anchor(who.value, link("identity", { filters: { id: who.id } }), { cls: "", aria: `All activity of ${who.value} on ${kind}` }),
      [kind, !subject && who.network && ` (${who.network})`,
        h("details", { class: "small" }, h("summary", {}, "Technical detail"), exactIdentity(who.id, who.scheme))],
      suggestionsReply.writable && button("Rename", () => askName(who), { cls: "link", aria: `Rename ${subject?.label || `${who.value} on ${kind}`}` }),
    ];
  })) : empty("No names yet", "Open an item or accept a suggestion to save a name.");
  return h("div", {}, queue, h("h2", { class: "saved-names" }, "Saved names"), saved);
}

async function corrections(_, signal) {
  const { items } = await get("/edits/corrections", {}, signal);
  return items.length ? h("ul", { class: "plain card edit-list" }, items.map((one) => h("li", {},
    h("b", {}, when(one)), h("span", { class: "quiet" }, plural(one.count, "correction")),
    anchor("Open item", link("search", { item: { key: one.key, rec: one.recording } }), small),
    one.kind === "signal" && anchor("See signal", itemLink(one), small))))
    : empty("No corrections yet", "Open an item and choose Correct. The decoded original is kept.");
}

function chooseLink(one, save) {
  edit({
    title: "Link edits to another item",
    body: [
      h("p", { class: "quiet" }, "Use the public key and recording from the item's source details."),
      field("New item key", { name: "key", required: true, minlength: 32, maxlength: 64 }),
      field("Recording", { name: "recording", value: one.recording, required: true, minlength: 32, maxlength: 32 }),
    ],
    save: "Link edits",
    onSave: (to) => save({ action: "link", to }),
  });
}

async function review(_, signal) {
  const { items } = await get("/edits/review", {}, signal);
  return items.length ? h("ul", { class: "plain card edit-list" }, items.map((one) => {
    async function save(decision) {
      await put("/edits/review", { item: publicItem(one), ...decision });
      edited();
    }
    const errorBox = h("p", { class: "problem live-empty", role: "alert" });
    return h("li", {}, h("div", {}, h("b", {}, when(one)), h("p", {}, one.reason),
      h("span", { class: "quiet" }, one.edits.map((kind) => labels[kind] || kind).join(", "))),
      h("div", { class: "acts" }, button("Link", () => chooseLink(one, save), small),
        button("Keep", async () => {
          try { await save({ action: "keep" }); } catch (error) { errorBox.textContent = error.message; }
        }, small)),
      errorBox);
  })) : empty("Nothing needs a look", "If reprocessing leaves an edited item in doubt, decide what to do with it here.");
}

async function searches(ctx, signal) {
  const id = ctx.address.filters.saved?.[0];
  if (id) {
    const saved = await get(`/edits/saved-searches/${encodeURIComponent(id)}`, {}, signal);
    if (!signal.aborted) ctx.go(savedSearchLink(saved), { replace: true });
    return null;
  }
  const { searches } = await get("/edits/saved-searches", {}, signal);
  return searches.length ? h("ul", { class: "plain card edit-list" }, searches.map((one) => {
    const path = `/edits/saved-searches/${encodeURIComponent(one.id)}`;
    const rename = () => edit({
      title: "Rename saved search",
      body: field("Name", { name: "name", value: one.name, required: true, maxlength: 120 }),
      onSave: async ({ name }) => {
        notice(await put(`${path}/rename`, { name, previous: one }));
        edited();
      },
    });
    const problem = h("p", { class: "problem", role: "alert", hidden: true });
    const errors = fieldErrors(problem);
    const remove = async () => {
      try {
        notice(await send("DELETE", path, one));
        edited();
      } catch (error) {
        errors.show(error.message);
      }
    };
    return h("li", {}, anchor(one.name, savedLink(one.id), { cls: "" }),
      anchor("Create alert", link("alerts", { tab: "new", filters: one.filters }), { cls: "btn small", aria: `Create alert for ${one.name}` }),
      button("Follow", () => follow(one), { ...small, aria: `Follow saved search ${one.name}` }),
      button("Rename", rename, { ...small, aria: `Rename saved search ${one.name}`, name: `rename saved search ${one.id}` }),
      button("Remove", remove, { ...small, aria: `Remove saved search ${one.name}` }), problem);
  })) : empty("No saved searches yet", "Use Save this search in Search to keep a set of filters.");
}

function heading(one) {
  const { edit, source } = one;
  if (edit.kind === "tag_management") {
    const { action, old, new: name } = edit.value;
    return `${{ rename: "Rename", merge: "Merge", delete: "Delete" }[action]} tag: ${old}${name ? ` → ${name}` : ""}`;
  }
  if (edit.kind === "rule" && edit.removed) return `Remove rule: ${edit.name} v${edit.version}`;
  if (edit.kind === "rule" || edit.kind === "veto") return `${edit.kind === "veto" ? "Exclude from" : "Run"} rule: ${edit.name} v${edit.version}`;
  if (["catalogue", "collection"].includes(edit.kind) && edit.value?.name) return `${labels[edit.kind]} · ${edit.value.name}`;
  const label = edit.tag ? `Tag: ${edit.tag}` : labels[edit.kind] || edit.kind;
  return [label, source !== "hand" && ` (${source === "worker" ? "after reprocessing" : "automatic"})`].filter(Boolean).join("");
}

function actions(one, status) {
  if (one.edit.kind === "tag_management") return [];
  const action = (text, how) => button(text, () => turn(one.id, how, status), { ...small, aria: `${text}: ${heading(one)}` });
  const saved = one.edit.kind === "bookmark" && one.counts.done > 0 && one.edit.value;
  return [saved && anchor(saved.note.slice(0, 48) || "Open bookmark", link(saved.views.length === 2 ? "compare" : "measure",
    { filters: { bookmark: one.edit.subject } }), { cls: "btn small" }),
    one.counts.failed > 0 && action("Retry failed items", "retry"),
    one.counts.done > 0 && action("Undo", "undo"),
    one.counts.undone > 0 && action("Redo", "redo")];
}

function outcomes(one) {
  return [one.summary, one.counts.failed > 0 && `${plural(one.counts.failed, "item")} failed`,
    one.counts.held > 0 && `${count(one.counts.held)} left alone`].filter(Boolean).join(". ");
}

async function history(ctx, signal) {
  const id = ctx.address.filters.change?.[0];
  if (id) return historyDetails(id, signal);
  const list = h("ul", { class: "plain card edit-list" });
  const foot = h("div", { class: "foot center" });
  async function load(after, trigger) {
    const reply = await get("/changes", { after, limit: 50 }, signal);
    if (signal.aborted) return;
    const rows = reply.changes.map((one) => {
      const status = h("p", { class: "quiet small", role: "status" });
      return h("li", {}, h("div", {}, h("b", {}, heading(one)), h("p", { class: "quiet" }, `${full(one.at)} · ${outcomes(one)}`), status),
        h("div", { class: "acts" }, part(one.id, heading(one), "Details"), actions(one, status)));
    });
    list.append(...rows);
    if (trigger === document.activeElement) rows[0]?.querySelector("a").focus();
    foot.replaceChildren(...(reply.after ? [button("Show older changes", async (event) => {
      const more = event.currentTarget;
      // Keep focus while loading without letting a second Enter request the same page.
      if (more.hasAttribute("aria-disabled")) return;
      more.setAttribute("aria-disabled", "true");
      try { await load(reply.after, more); } catch (error) { if (!signal.aborted) foot.textContent = error.message; }
    })] : []));
    return reply.changes.length;
  }
  return await load() ? h("div", {}, h("p", {}, "Undo leaves later changes alone."), list, foot)
    : empty("No changes yet", "Tags, names, notes and corrections are kept here.");
}

async function historyDetails(id, signal) {
  const path = `/changes/${encodeURIComponent(id)}`;
  const one = await get(path, { limit: 50 }, signal);
  const job = one.job && await get(`/jobs/${one.job}`, {}, signal);
  const status = h("p", { class: "quiet", role: "status" }, job && `Job ${job.state}: ${count(job.progress)} of ${count(job.total)} checked.`);
  const entries = h("ul", { class: "plain edit-list" });
  const foot = h("div", { class: "foot center" });
  function lines(reply, skip) {
    const item = (one) => one.key && anchor(one.t ? when(one) : `Item ${one.key.slice(0, 12)}…`, itemLink(one), { cls: "" });
    entries.append(...[
      ...reply.failures.map((one) => h("li", {}, h("span", {}, one.problem), item(one))),
      ...reply.changes.map((one) => h("li", {}, h("span", {}, one.problem || one.result), one.item && item(one.item))),
    ]);
    foot.replaceChildren(...(Math.max(one.counts.failed, one.counts.total - one.counts.failed) > skip + 50
      ? [button("Show more items", async () => {
        try { lines(await get(path, { skip: skip + 50, failure_skip: skip + 50, limit: 50 }, signal), skip + 50); }
        catch (error) { if (!signal.aborted) foot.textContent = error.message; }
      })] : []));
  }
  lines(one, 0);
  const watching = job && ["waiting", "running"].includes(job.state);
  return h("div", { class: "card edit-change" }, anchor("All changes", link("tags", { tab: "history" }), { cls: "" }),
    h("h2", {}, heading(one)), h("p", {}, outcomes(one)), status,
    job?.error && h("p", { class: "problem" }, job.error),
    h("div", { class: "acts" }, watching ? button("Check progress", edited, small) : actions(one, status)), entries, foot);
}

const READ = { __proto__: null, tags, names, corrections, history, saved: searches, review };

function render(view, ctx) {
  const out = h("section", { class: "edit-body" }, message("loading"));
  view.append(...ctx.head("Your changes sit beside the decoded original."), out);
  let next;
  async function refresh() {
    if (!view.isConnected) return;
    next?.abort();
    next = new AbortController();
    const signal = AbortSignal.any([ctx.signal, next.signal]);
    try {
      const body = await (READ[ctx.address.tab] || tags)(ctx, signal);
      if (body && !signal.aborted) redraw(() => out.replaceChildren(body));
    } catch (error) {
      if (!signal.aborted) out.replaceChildren(message("error", { text: error.message, actions: [button("Try again", refresh)] }));
    }
  }
  editEvents.addEventListener("edited", refresh, { signal: ctx.signal });
  view.refreshEdits = refresh;
  refresh();
}

export default { title: "Tags and rules", styles: true, render, resume: (view) => view.refreshEdits?.() };

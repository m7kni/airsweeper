// The editor uses the same address filters and question as Search. Only a successful
// preview of this exact draft can arm Save. Late replies cannot re-arm a changed form.
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { edited, editEvents, historyLink, itemLink, put } from "../core/editing.js";
import { redraw } from "../core/focus.js";
import { count, mhz } from "../core/format.js";
import { anchor, button, check, chip, field } from "../core/parts.js";
import { describe, question } from "../core/results.js";
import { completeQuery } from "../core/search-complete.js";
import { message } from "../core/states.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const labels = { add: "To add", remove: "To remove", already: "Already tagged", excluded: "Excluded by hand" };
const listing = link("rules");

function previewLists(reply, more) {
  const list = h("ul", { class: "plain rule-items" });
  const foot = h("div", { class: "acts" });
  const choices = h("div", { class: "acts", role: "group", "aria-label": "Preview lists" });
  function show(name, start = 0, trigger) {
    const part = reply.lists[name];
    for (const b of choices.children) b.setAttribute("aria-pressed", String(b.dataset.name === name));
    list.setAttribute("aria-label", labels[name]);
    if (!start) list.replaceChildren();
    const rows = part.items.slice(start).map((one) => h("li", {},
      anchor(`${full(one.t)}, ${mhz(one.freq_hz)} · ${one.kind}`, itemLink(one), { cls: "" }),
      one.shared && h("span", { class: "quiet" }, " Also tagged elsewhere")));
    list.append(...rows);
    if (trigger === document.activeElement) rows[0]?.querySelector("a").focus();
    if (!part.count) list.append(h("li", { class: "quiet" }, "No items in this list."));
    foot.replaceChildren();
    if (part.more) foot.append(button("Show more", async (event) => {
      if (part.loading) return;
      part.loading = true;
      const clicked = event.currentTarget;
      clicked.setAttribute("aria-disabled", "true");
      const last = part.items.at(-1);
      const next = await more(last.key + last.recording);
      part.loading = false;
      if (next) {
        const shown = part.items.length;
        part.items.push(...next.lists[name].items);
        part.more = next.lists[name].more;
        if (choices.querySelector('[aria-pressed="true"]').dataset.name === name) show(name, shown, clicked);
      }
    }, { disabled: part.loading }));
  }
  for (const [name, label] of Object.entries(labels)) {
    choices.append(button(`${label}: ${count(reply.lists[name].count)}`, () => show(name), { name, pressed: false }));
  }
  show(Object.keys(labels).find((name) => reply.lists[name].count) || "add");
  return h("section", { class: "card rule-preview" }, h("h2", {}, `Preview · ${reply.rule.name} v${reply.rule.version}`), choices,
    h("p", { class: "quiet small" }, "Other sources keep their tags. This rule records its own match even when an item is already tagged."), list, foot);
}

function editor(ctx, rule) {
  const filters = structuredClone(rule?.filters || ctx.filters);
  const chips = h("div", { class: "acts" });
  const status = h("p", { role: "status", class: "quiet" });
  const output = h("div");
  const save = button("Save rule", commit, { cls: "main", disabled: true });
  const inputs = h("fieldset", {},
    h("h2", {}, rule ? `Change ${rule.name} · v${rule.version}` : "New automatic rule"),
    h("div", { class: "rule-fields" },
      field("Rule name", { name: "name", value: rule?.name, required: true, maxlength: 120 }),
      field("Tag to apply", { name: "tag", value: rule?.tag, required: true, maxlength: 120 })),
    field("Search conditions", { name: "q", value: filters.q?.join(" "), hint: "Use the same words and conditions as Search. Leave empty for all items matching the filters below." }),
    chips, check("Apply this rule", { name: "enabled", checked: rule?.enabled ?? true }),
    h("div", { class: "acts" }, button("Preview", preview), save, anchor("Cancel", listing)), status);
  const form = h("form", { class: "card rule-editor", on: { input: clear, change: clear, submit: (e) => { e.preventDefault(); preview(); } } }, inputs);
  completeQuery(form.elements.q, ctx.signal);
  let generation = 0;
  let approved;
  function clear() {
    generation++;
    approved = null;
    save.disabled = true;
    output.replaceChildren();
    status.textContent = "Preview the changes before saving.";
  }
  function conditions() {
    chips.replaceChildren();
    for (const [key, values] of Object.entries(filters)) {
      if (key === "q") continue;
      values.forEach((value, i) => chips.append(chip(describe(key, value), { remove: () => {
        clear();
        values.splice(i, 1);
        if (!values.length) delete filters[key];
        conditions();
      } })));
    }
  }
  function draft() {
    const { name, tag, q, enabled } = Object.fromEntries(new FormData(form));
    const address = { ...filters, q: q.trim() ? [q.trim()] : [] };
    const search = question(address);
    if (rule) search.zone = rule.zone;
    return { id: rule?.id, version: rule?.version, name, tag, enabled: Boolean(enabled), filters: address, search };
  }
  function fail(error, mine) {
    if (mine !== generation) return;
    clear();
    status.textContent = error.message;
  }
  async function preview() {
    clear();
    if (!form.reportValidity()) return;
    const mine = generation;
    status.textContent = "Checking all matching items…";
    try {
      const data = draft();
      const reply = await put("/rules/preview", data);
      if (mine !== generation) return;
      approved = { ...data, id: reply.rule.id, token: reply.token };
      output.replaceChildren(previewLists(reply, async (after) => {
        try { return await put("/rules/preview", { ...approved, after }); }
        catch (error) { fail(error, mine); }
      }));
      status.textContent = "Save will check this preview again.";
      save.disabled = false;
    } catch (error) { fail(error, mine); }
  }
  async function commit() {
    if (!approved || inputs.disabled) return;
    const mine = generation;
    inputs.disabled = true;
    status.textContent = "Checking and saving…";
    try {
      const reply = await put("/rules/save", approved);
      if (mine !== generation) return;
      clear();
      edited();
      ctx.go(listing, { replace: true });
      toast(reply.change ? "Rule saved." : "Nothing changed.", reply.change && { label: "History", run: () => ctx.go(historyLink(reply.change)) });
    } catch (error) { fail(error, mine); }
    finally { inputs.disabled = false; }
  }
  clear();
  conditions();
  editEvents.addEventListener("edited", clear, { signal: ctx.signal });
  return { body: h("div", { class: "rule-layout" }, form, output), clear };
}

function render(view, ctx) {
  const out = h("section", { class: "rule-body" }, message("loading"));
  view.append(...ctx.head("Preview the effect on existing items. Active rules also check new recordings."), out);
  async function toggle(rule, action, trigger) {
    if (trigger.hasAttribute("aria-disabled")) return;
    trigger.setAttribute("aria-disabled", "true");
    // Use the exact saved predicate, not a new interpretation of the displayed search.
    const { id, version, name, tag, filters, filter, zone } = rule;
    const draft = { id, version, name, tag, filters, enabled: !rule.enabled, search: { filter, zone } };
    try {
      const { token, lists } = await put("/rules/preview", draft);
      if (!trigger.isConnected || ctx.signal.aborted) return;
      const matches = lists.add.count + lists.already.count + lists.excluded.count;
      const amount = (n, label) => `${count(n)} ${label}${n === 1 ? "" : "s"}`;
      const summary = draft.enabled ? `${amount(matches, "matching item")}; ${amount(lists.add.count, "tag")} to add.`
        : `${amount(lists.remove.count, "tag")} to remove. Other sources keep their tags.`;
      let saved = false;
      const dialog = edit({ title: `${action}: ${name}`, body: h("p", {}, summary), save: action, onSave: async () => {
        const reply = await put("/rules/save", { ...draft, token });
        saved = true;
        edited();
        toast(draft.enabled ? "Rule turned on." : "Rule turned off.",
          reply.change && { label: "History", run: () => ctx.go(historyLink(reply.change)) });
      } });
      dialog.addEventListener("close", () => { if (saved && out.isConnected) load(); }, { once: true });
    } catch (error) {
      if (ctx.signal.aborted) return;
      toast(error.message);
      if (error.status === 409) load();
    } finally {
      trigger.removeAttribute("aria-disabled");
    }
  }
  function remove(rule) {
    let removed = false;
    const dialog = edit({ title: `Remove ${rule.name}?`, save: "Remove rule",
      body: h("p", {}, "This rule is off. Its history and previous edits will stay. You can undo this in History."),
      onSave: async () => {
        const { change } = await send("DELETE", `/rules/${rule.id}`, { version: rule.version });
        removed = true;
        edited();
        toast("Rule removed.", { label: "History", run: () => ctx.go(historyLink(change)) });
      } });
    dialog.addEventListener("close", () => { if (removed && out.isConnected) load(); }, { once: true });
  }
  async function load() {
    try {
      const { rules, writable } = await get("/rules", {}, ctx.signal);
      if (writable && (ctx.tab === "new" || ctx.tab === "edit")) {
        const rule = rules.find((one) => one.id === ctx.filters.rule?.[0]);
        if (ctx.tab === "edit" && !rule) throw new Error("This rule is no longer available.");
        const edit = editor(ctx, rule);
        view.invalidate = edit.clear;
        out.replaceChildren(edit.body);
        return;
      }
      redraw(() => out.replaceChildren(h("div", { class: "acts" }, writable ? anchor("New rule", link("rules", { tab: "new" }), { cls: "btn main" }) : "Editing is not set up.", anchor("Open Search", link("search"))),
        rules.length ? h("ul", { class: "plain card rule-list" }, rules.map((one) => {
          const action = one.enabled ? "Turn off" : "Turn on";
          return h("li", {},
            h("b", {}, `${one.name} · v${one.version}`), chip(one.tag), one.enabled ? "On" : "Off",
            writable && button(action, ({ currentTarget }) => toggle(one, action, currentTarget), { cls: "small", name: `Toggle rule ${one.id}` }),
            writable && !one.enabled && button("Remove rule", () => remove(one), { cls: "small" }),
            writable && anchor("Create alert", link("alerts", { tab: "new", filters: one.filters }), { cls: "btn small", aria: `Create alert for ${one.name}` }),
            anchor("See matches", link("search", { filters: one.filters }), { cls: "btn small" }),
            writable && anchor("Edit", link("rules", { tab: "edit", filters: { rule: one.id } }), { cls: "btn small", aria: `Edit ${one.name}` }));
        })) : message("empty", { title: "No automatic rules yet", text: "Try a search, then choose Make a rule above the results." })));
    } catch (error) {
      if (!ctx.signal.aborted) out.replaceChildren(message("error", { text: error.message, actions: [button("Try again", load)] }));
    }
  }
  view.refreshRules = load;
  load();
}

export default { title: "Tags and rules", styles: true, render, leave: (view) => view.invalidate?.(), resume: (view) => { if (!view.invalidate) view.refreshRules(); } };

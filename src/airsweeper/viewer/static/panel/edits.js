// Edits sit beside the decoded item; the original and any correction use the item reply.
import { link } from "../core/address.js";
import { addToBook } from "../core/collections.js";
import { edit } from "../core/dialog.js";
import { $, h } from "../core/dom.js";
import { apply, askName, edited, publicItem, put, turn } from "../core/editing.js";
import { schemeName, statusName } from "../core/names.js";
import { anchor, button, chip, field } from "../core/parts.js";
import { address, openItem } from "../core/router.js";
import { command } from "../core/shortcuts.js";
import { beside } from "../core/suggestions.js";
import { toast } from "../core/toast.js";
import { about } from "./shared/item.js";

const securely = async (work) => {
  try { await work(); } catch (error) { toast(error.message); }
};
const tagLink = (tag) => link("search", { filters: { tag, routine: "yes" } });

const reading = (found) => found.transcripts.find((one) => one.state === "done" && one.text);

/** Use the same guarded change and undo as the item editor, even on a neighbouring turn. */
export async function editTranscript(item, ctx) {
  await securely(async () => {
    const found = await about(item, ctx);
    if (!found || ctx.signal.aborted) return;
    const original = reading(found);
    if (!original) return toast("No automatic transcript is available.");
    const was = found.corrections.find((one) => one.field === "transcript")?.corrected ?? null;
    if (was !== null && typeof was !== "string") return toast("The saved correction is not visible.");
    edit({
      title: "Correct transcript",
      body: [h("p", {}, original.text), field("Corrected transcript", { name: "words", rows: 4, value: was ?? original.text,
        maxlength: 3000, hint: "Leave blank to use the automatic transcript." })],
      onSave: async ({ words }) => {
        const before = address().item;
        const reply = await apply({ kind: "correction", subject: "transcript", items: [publicItem(found)], value: words.trim() || null, was });
        // The panel loads corrections for its selected turn. Do not move a reader who left during the save.
        if (reply.counts?.done && before && address().item === before &&
            (before.key !== item.key || (before.rec && before.rec !== item.rec))) openItem(item);
        return reply;
      },
    });
  });
}

function correct(found, save) {
  // The detail API has already removed hidden parts. They are not offered in the editor.
  const message = found.texts.find((text) => text.part === "message" && !text.hidden);
  const options = new Map([["type", ["Type", found.type]]]);
  if (message) options.set("text", ["Text", message.text]);
  function add(parts) {
    for (const part of parts) {
      if (part.parts) add(part.parts);
      const match = /^field\.([\w.-]+):/.exec(part.find || "");
      if (match && !part.hidden && part.value !== null) options.set(match[1], [part.label, part.value]);
    }
  }
  add(found.fields);
  add(found.call);
  add(found.signal);
  const corrections = new Map(found.corrections.map((one) => [one.field, one]));
  const transcript = reading(found);
  if (transcript) options.set("transcript", ["Transcript", transcript.text]);
  const initial = transcript ? "transcript" : message ? "text" : "type";
  const value = field("Corrected value", { name: "value", maxlength: 3000, hint: "Leave blank to use the decoded original." });
  const input = $("input", value);
  const original = h("p", { class: "quiet" });
  function choose(name) {
    const correction = corrections.get(name);
    const from = options.get(name)[1];
    input.value = correction?.corrected ?? from;
    const callStatus = name === "status" && found.call.some((part) => part.name === name);
    original.textContent = `The decoder said: ${callStatus ? statusName(from) : from}`;
  }
  const subject = field("Field", {
    name: "subject", value: initial, options: [...options].map(([name, [label]]) => [name, label]),
    on: { change: ({ target }) => choose(target.value) },
  });
  choose(initial);
  const dialog = edit({
    title: "Correct this item",
    body: [subject, original, value],
    onSave: ({ subject, value }) => save("correction", value.trim() || null,
      { subject, was: corrections.get(subject)?.corrected ?? null }),
  });
  input.focus();
  input.select();
  return dialog;
}

command("favourite", () => $("#item-star")?.click());

export default {
  title: "Your edits",
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found) return null;
    const selected = publicItem(found);
    const current = await ctx.load(`/edits/items/${selected.key}`, { recording: selected.recording });
    if (!current.available) return null;
    const save = (kind, value, extra) => apply({ kind, value, items: [selected], ...extra });
    const star = button("Favourite", () => securely(() => save("favourite", current.favourite ? null : true)),
      { id: "item-star", cls: "small", icon: "star", pressed: current.favourite });
    const note = () => edit({
      title: "Edit the note",
      body: field("Note", { name: "note", value: current.note || "", rows: 3, hint: "Leave blank to remove the note." }),
      onSave: ({ note }) => save("note", note, { was: current.note }),
    });
    return h("div", {},
      current.writable && h("div", { class: "acts" }, star, button(current.note ? "Edit note" : "Add note", note, { cls: "small", name: "edit note" }),
        button("Correct", () => correct(found, save), { cls: "small" }),
        button("Add to collection", () => addToBook(selected), { cls: "small" })),
      current.note && h("p", { class: "note-box" }, current.note),
      current.tags.length > 0 && h("div", { class: "acts", "aria-label": "Tags" }, current.tags.map((tag) => [
        tag.manual && chip(tag.name, { href: tagLink(tag.name), remove: current.writable && (() => securely(() => save("tag", null, { tag: tag.name }))) }),
        tag.rules?.map((rule) => chip(`${tag.name} · ${rule.name} v${rule.version}`, {
          href: tagLink(tag.name), auto: true,
          remove: current.writable && (() => securely(async () => {
            const reply = await put(`/rules/${rule.id}/exclude`, { item: selected, tag: tag.id, version: rule.version });
            edited();
            toast("This rule will leave the tag off this item.", { label: "Undo", run: () => turn(reply.change, "undo") });
          })),
        })),
      ])),
      beside(found, ctx),
      found.identities.length > 0 && h("ul", { class: "plain" }, found.identities.map((who) => {
        const action = who.name ? "Rename" : "Name";
        const target = `${who.value} on ${schemeName(who.scheme)}`;
        return h("li", {},
          anchor(who.name ? `${who.name} (${who.value})` : who.value, link("identity", { filters: { id: who.id } }), { cls: "" }),
          current.writable && button(action, () => askName(who), { cls: "link", name: `Name ${target}`, aria: `${action} ${target}` }));
      })));
  },
};

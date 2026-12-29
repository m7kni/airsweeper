// A collection is one edit. Save the revision we saw, even when adding just one item.
import { link } from "./address.js";
import { get, send } from "./api.js";
import { edit } from "./dialog.js";
import { h } from "./dom.js";
import { edited, editEvents, notice } from "./editing.js";
import { field } from "./parts.js";
import { go } from "./router.js";
import { region } from "./states.js";
import { toast } from "./toast.js";

export const collectionLink = (id, tab) => link("collections", { filters: { id }, tab });
export const entryLink = (entry) => link("catalogue", { filters: { entry } });
export const nameField = (value) => field("Collection name", { name: "name", value, required: true, maxlength: 120 });
export const evidenceFields = (item = {}) => [
  field("Written evidence", { name: "evidence", rows: 4, maxlength: 8000, value: item.evidence }),
  field("Verification", { name: "check", value: String(item.verified ?? ""),
    options: [["", "No verdict"], ["true", "Verified"], ["false", "Unverified"]] }),
];
export const evidence = ({ evidence, check }) => ({ evidence, verified: check ? check === "true" : null });

export async function saveBook({ id, revision, name, items }, remove = false) {
  const path = id ? `/collections/${id}` : "/collections";
  const result = await send(remove ? "DELETE" : "POST", path, remove ? { revision } : { revision, name, items });
  notice(result.change);
  edited();
  return result.id;
}

/** Open the new list or one that took an item from the details panel. */
export async function addToBook(item) {
  try {
    const { collections, writable } = await get("/collections");
    if (!writable) return toast("This viewer is read only.");
    const selected = Array.isArray(item) ? item : [item];
    if (selected.length > 500) return toast("A collection holds at most 500 items. Select fewer rows.");
    const create = nameField("");
    const choose = collections.length && field("Collection", { name: "id",
      options: [["", "New collection"], ...collections.map((c) => [c.id, `${c.name} (${c.count})`])],
      on: { change: ({ target }) => {
        create.hidden = Boolean(target.value);
        create.querySelector("input").disabled = create.hidden;
      } },
    });
    edit({
      title: "Add to collection",
      body: [choose || null, create,
        selected.length > 1 && h("p", {}, `Use this evidence for ${selected.length} selected items. Existing entries keep their evidence.`), evidenceFields()],
      onSave: async (form) => {
        const book = form.id ? await get(`/collections/${form.id}`) : { name: form.name, items: [] };
        const key = (one) => one.entry || `${one.recording}:${one.key}`;
        const present = new Set(book.items.map(key));
        const before = book.items.length;
        for (const one of selected) {
          if (present.has(key(one))) continue;
          book.items.push({ ...one, ...evidence(form) });
          present.add(key(one));
        }
        if (book.items.length === before) throw new Error("Already in this collection.");
        if (book.items.length > 500) throw new Error("A collection holds at most 500 items. Choose another collection.");
        go(collectionLink(await saveBook(book)));
      },
    });
  } catch (error) { toast(error.message); }
}

/** Only refresh the visible screen. Back has its own refresh. */
export function library(view, ctx, sub, right, load, show) {
  const part = region({ ...ctx, address: { filters: {} } }, { load, show });
  view.append(...ctx.head(sub, right), part.node);
  view.refresh = part.reload;
  editEvents.addEventListener("edited", () => {
    if (view.isConnected) part.reload();
  }, { signal: ctx.signal });
  part.reload();
}

export function stopSound(view) {
  for (const audio of view.querySelectorAll("audio")) audio.pause();
}

export function listen(href, title) {
  const problem = h("p", { class: "problem", hidden: true }, "This recording is not available now.");
  return [h("audio", { src: href, "aria-label": title, preload: "none", controls: true,
    on: { error: () => { problem.hidden = false; } } }), problem];
}

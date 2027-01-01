import tag from "../actions/tag.js";
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { collectionLink, entryLink, evidence, evidenceFields, library, listen, nameField, saveBook, stopSound } from "../core/collections.js";
import { confirm, edit, inform } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { itemLink, publicItem } from "../core/editing.js";
import { count, mhz } from "../core/format.js";
import { anchor, badge, button, check, field, note, tabs } from "../core/parts.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const small = { cls: "small" };
const itemId = (item) => item.entry || `${item.recording.replaceAll("-", "")}:${item.key}`;
const endpoint = (id) => `/collections/${encodeURIComponent(id)}`;

async function withHealth(book, signal) {
  // Labels already establish that a direct link is current. Ask only about missing pairs.
  const pending = book.writable ? book.items.flatMap((item, i) => item.entry || book.records[i]
    ? [] : [[i, publicItem(item)]]) : [];
  const health = [];
  for (let start = 0; start < pending.length && !signal.aborted; start += 200) {
    const batch = pending.slice(start, start + 200);
    try {
      const { items } = await send("POST", "/items/resolve", { items: batch.map(([, item]) => item) });
      batch.forEach(([i], j) => { health[i] = items[j]; });
    } catch (error) {
      return { ...book, health, healthError: error.message };
    }
  }
  return { ...book, health };
}

function linkHealth(book, i) {
  const result = book.health[i];
  if (!result || result.status === "current") return null;
  if (result.status === "gone") return badge("Link missing", { tone: "bad" });
  if (result.status === "ambiguous") return badge("More than one possible match", { tone: "bad" });
  if (result.status !== "moved") return null;
  const moved = publicItem(result);
  const already = book.items.some((other, j) => i !== j && itemId(other) === itemId(moved));
  return h("div", { class: "acts" }, badge("Item moved"),
    anchor("Inspect new link", itemLink(moved), small),
    book.writable && (already ? note("The new link is already in this collection.") : button("Repair link", async ({ currentTarget }) => {
      currentTarget.disabled = true;
      try {
        await saveBook({ ...book, items: book.items.with(i, { ...book.items[i], ...moved }) });
      } catch (error) {
        toast(error.message);
        currentTarget.disabled = false;
      }
    }, small)));
}
const newBook = (ctx) => edit({
  title: "New collection", body: nameField(""), save: "Create",
  onSave: async ({ name }) => ctx.go(collectionLink(await saveBook({ name, items: [] }))),
});

function index(ctx, { collections, writable }) {
  return h("section", { class: "card" },
    h("div", { class: "head" }, h("h2", {}, "Your collections"),
      writable && button("New collection", () => newBook(ctx), { cls: "main", icon: "plus" })),
    collections.length ? h("ul", { class: "plain" }, collections.map(({ name, id, count: n, unverified }) => h("li", {},
      anchor(name, collectionLink(id), { cls: "btn link" }),
      h("span", { class: "quiet" }, `${count(n)} ${n === 1 ? "item" : "items"}`),
      unverified > 0 && anchor(`${count(unverified)} unverified`, collectionLink(id, "unverified"), small))))
      : h("p", {}, "No collections yet."),
    writable ? h("p", { class: "quiet" }, "Open an item in Search and choose Add to collection to save it with your evidence.")
      : note("This viewer is read only."));
}

function share(book) {
  const href = new URL(collectionLink(book.id), location.href).href;
  const box = inform("Share this collection",
    h("p", {}, "Only share with people allowed to read this viewer. The link opens the current version, including later changes."),
    field("Collection link", { readonly: true, value: href }));
  box.querySelector("input").select();
}

function reorder(book, from, to) {
  const items = book.items.toSpliced(from, 1);
  items.splice(to, 0, book.items[from]);
  return saveBook({ ...book, items });
}

function controls(book, i) {
  const item = book.items[i];
  const replace = (next) => saveBook({ ...book, items: book.items.with(i, next) });
  const change = () => edit({
    title: "Edit evidence", body: evidenceFields(item),
    onSave: (form) => replace({ ...item, ...evidence(form) }),
  });
  const remove = () => confirm({
    title: "Remove this item?", text: "The original will stay where it is. You can undo this in History.",
    action: "Remove", onConfirm: () => saveBook({ ...book, items: book.items.toSpliced(i, 1) }),
  });
  const move = (offset) => async (event) => {
    const trigger = event.currentTarget;
    try {
      await reorder(book, i, i + offset);
      // At either end only the reverse move will be enabled when this row is redrawn.
      if (i + offset === 0) trigger.dataset.name = "Move down";
      if (i + offset === book.items.length - 1) trigger.dataset.name = "Move up";
    } catch (error) { toast(error.message); }
  };
  return h("div", { class: "acts" },
    button("Edit evidence", change, small),
    button("Move up", move(-1), { ...small, disabled: !i }),
    button("Move down", move(1), { ...small, disabled: i + 1 === book.items.length }),
    button("Set position", () => edit({ title: "Move item", body: field("Position", {
      name: "position", type: "number", required: true, min: 1, max: book.items.length, value: i + 1,
    }), onSave: ({ position }) => reorder(book, i, Number(position) - 1) }), small),
    button("Remove", remove, { cls: "link small" }));
}

function member(book, item, i, pick) {
  const row = book.records[i];
  const state = item.verified === null ? "No verdict" : item.verified ? "Verified" : "Unverified";
  const name = !row ? "Item no longer available" : item.entry ? row.personal?.name || row.name
    : `${row.name} · ${mhz(row.hz)} · ${full(row.t)}`;
  const href = item.entry ? entryLink(item.entry) : itemLink({ ...item, kind: row?.kind });
  const old = row?.examples?.[0];
  const audio = old?.files.audio;
  const drag = "application/x-collection-position";
  const on = book.writable ? {
    dragstart(event) { event.dataTransfer.setData(drag, `${book.revision}:${i}`); },
    dragover(event) { if (event.dataTransfer.types.includes(drag)) event.preventDefault(); },
    drop(event) {
      event.preventDefault();
      const [revision, position] = event.dataTransfer.getData(drag).split(":");
      const from = Number(position);
      if (revision === book.revision && Number.isInteger(from) && book.items[from] && from !== i) {
        reorder(book, from, i).catch((error) => toast(error.message));
      }
    },
  } : {};
  return h("li", { class: "card", "data-key": itemId(item), draggable: String(book.writable), on },
    h("div", { class: "acts" }, h("strong", { class: "quiet num" }, i + 1),
      book.writable && check(`Select item ${i + 1}`, { on: { change: ({ target }) => pick(i, target.checked) } }),
      h("h3", {}, row ? anchor(name, href, { cls: "" }) : name),
      badge(state, { tone: item.verified ? "good" : "" })),
    linkHealth(book, i),
    row?.description && h("p", { class: "original" }, row.description),
    item.evidence && h("p", { class: "note-box" }, item.evidence),
    row?.personal?.note && h("p", {}, row.personal.note),
    old && (row.personal?.links?.[0] && !row.missing?.includes("0")
      ? anchor("Open matched item", itemLink(row.personal.links[0]), small)
      : anchor("Review original", href, { cls: "btn link small" })),
    audio && listen(`/api/v1/catalogue/files/${audio}`, name),
    book.writable && controls(book, i));
}

function bulk(book, indices) {
  const selected = new Set();
  const status = h("span", { role: "status", class: "quiet" });
  const apply = (items) => saveBook({ ...book, items });
  const verify = button("Verify selected", async () => {
    verify.disabled = true;
    try {
      await apply(book.items.map((item, i) => selected.has(i) ? { ...item, verified: true } : item));
    } catch (error) { toast(error.message); draw(); }
  }, small);
  const remove = button("Remove selected", () => confirm({ title: "Remove the selected items?", action: "Remove",
    text: "The originals will stay where they are. You can undo this in History.",
    onConfirm: () => apply(book.items.filter((_, i) => !selected.has(i))) }), small);
  const taggable = () => [...selected].filter((i) => !book.items[i].entry && book.records[i]);
  const tagItems = button("Tag selected", () => tag.run({ items: taggable().map((i) => book.items[i]), address: { filters: {} } }), small);
  const all = check("Select all shown", { on: { change: ({ target }) => {
    for (const box of rows.querySelectorAll('input[type="checkbox"]')) box.checked = target.checked;
    selected.clear();
    if (target.checked) indices.forEach((i) => selected.add(i));
    draw();
  } } });
  const selectAll = all.querySelector("input");
  function draw() {
    status.textContent = `${count(selected.size)} selected`;
    verify.disabled = remove.disabled = !selected.size;
    tagItems.disabled = !taggable().length;
    selectAll.checked = selected.size === indices.length;
    selectAll.indeterminate = !!selected.size && !selectAll.checked;
  }
  const rows = h("ol", {}, indices.map((i) => member(book, book.items[i], i, (index, checked) => {
    if (checked) selected.add(index);
    else selected.delete(index);
    draw();
  })));
  draw();
  return [h("div", { class: "acts" }, all, verify, tagItems, remove, status), rows];
}

function sortBook(book) {
  edit({ title: "Sort collection", body: field("New order", { name: "order", options: [["time", "Newest first"], ["frequency", "Lowest frequency first"]] }),
    save: "Save order", onSave: ({ order }) => {
      const value = (i) => order === "time" ? -Date.parse(book.records[i]?.t) : book.records[i]?.hz;
      const items = book.items.map((item, i) => [item, value(i)]).sort(([, a], [, b]) =>
        (Number.isFinite(a) ? a : Infinity) - (Number.isFinite(b) ? b : Infinity)).map(([item]) => item);
      return saveBook({ ...book, items });
    } });
}

function detail(ctx, book) {
  const rename = () => edit({
    title: "Rename collection", body: nameField(book.name),
    onSave: ({ name }) => saveBook({ ...book, name }),
  });
  const remove = () => confirm({
    title: "Delete this collection?", action: "Delete collection",
    text: "The items stay in the viewer. You can restore the collection from History.",
    onConfirm: async () => {
      await saveBook(book, true);
      ctx.go(link("collections"), { replace: true });
    },
  });
  const views = [
    ["All", undefined, () => true],
    ["Verified", "verified", (item) => item.verified === true],
    ["Unverified", "unverified", (item) => item.verified === false],
    ["No verdict", "no-verdict", (item) => item.verified === null],
    ["Needs a match", "unlinked", (item, i) => item.entry && (book.records[i]?.missing?.length || book.records[i]?.examples?.some((_, n) => !book.records[i].personal?.links?.[n]))],
  ];
  const current = views.find(([, tab]) => tab === ctx.tab) || views[0];
  const indices = book.items.flatMap((item, i) => current[2](item, i) ? [i] : []);
  // A collection is already bounded and ordered. Play the saved receptions, not the scanner's preferred copies.
  const calls = indices.filter((i) => book.records[i]?.audio).map((i) => {
    const { key, recording: rec } = book.items[i];
    return { key, rec };
  });
  const play = button("Play all calls", () => document.dispatchEvent(new CustomEvent("viewer:play", {
    cancelable: true, detail: { calls },
  })), { ...small, icon: "play", disabled: !calls.length });
  const map = anchor("View on Map", link("map", { filters: { collection: book.id, view: current[1] } }),
    { cls: "btn small", icon: "map" });
  return h("section", { class: "collection" },
    h("div", { class: "head" }, h("h2", {}, book.name),
      h("div", { class: "acts" }, book.writable && button("Rename", rename, small), button("Share link", () => share(book), small),
        book.writable && book.items.length > 1 && button("Sort collection", () => sortBook(book), small), play, map,
        [["JSON", "json"], ["Markdown", "md"], ["ZIP", "zip"]].map(([label, format]) =>
          anchor(`Export ${label}`, `/api/v1/collections/${book.id}/export?format=${format}`, { cls: "btn small", icon: "down" })))),
    tabs("Show receptions", views.map((view) =>
      [`${view[0]} (${book.items.filter(view[2]).length})`, collectionLink(book.id, view[1]), view === current])),
    book.healthError && note("Link health could not be checked. ", book.healthError),
    indices.length ? (book.writable ? bulk(book, indices) : h("ol", {}, indices.map((i) => member(book, book.items[i], i))))
      : note(book.items.length ? "No items in this view." : "This collection is empty."),
    h("div", { class: "acts" }, anchor("Find items in Search", link("search")),
      book.writable && button("Delete collection", remove, { cls: "small" })));
}

export default {
  title: "Collections", styles: true,
  render(view, ctx) {
    const id = ctx.filters.id?.[0];
    library(view, ctx, "Keep items in order with the evidence for each one.",
      id && anchor("All collections", link("collections")),
      async (signal) => id ? withHealth(await get(endpoint(id), {}, signal), signal) : get("/collections", {}, signal),
      (data) => id ? detail(ctx, data) : index(ctx, data));
  },
  resume: (view) => view.refresh(),
  leave: stopSound,
};

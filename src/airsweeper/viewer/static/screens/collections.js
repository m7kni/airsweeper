import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { collectionLink, entryLink, evidence, evidenceFields, library, listen, nameField, saveBook, stopSound } from "../core/collections.js";
import { confirm, edit, inform } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { itemLink } from "../core/editing.js";
import { count, mhz } from "../core/format.js";
import { anchor, badge, button, field, note, tabs } from "../core/parts.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const small = { cls: "small" };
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

function member(book, item, i) {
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
  return h("li", { class: "card", "data-key": item.entry || item.key + item.recording, draggable: String(book.writable), on },
    h("div", { class: "acts" }, h("strong", { class: "quiet num" }, i + 1),
      h("h3", {}, row ? anchor(name, href, { cls: "" }) : name),
      badge(state, { tone: item.verified ? "good" : "" })),
    row?.description && h("p", { class: "original" }, row.description),
    item.evidence && h("p", { class: "note-box" }, item.evidence),
    row?.personal?.note && h("p", {}, row.personal.note),
    old && (row.personal?.links?.[0] && !row.missing?.includes("0")
      ? anchor("Open matched item", itemLink(row.personal.links[0]), small)
      : anchor("Review original", href, { cls: "btn link small" })),
    audio && listen(`/api/v1/catalogue/files/${audio}`, name),
    book.writable && controls(book, i));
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
    ["Needs a match", "unlinked", (item, i) => item.entry && (book.records[i]?.missing?.length || book.records[i]?.examples?.some((_, n) => !book.records[i].personal?.links?.[n]))],
  ];
  const current = views.find(([, tab]) => tab === ctx.tab) || views[0];
  const rows = book.items.map((item, i) => current[2](item, i) && member(book, item, i)).filter(Boolean);
  return h("section", { class: "collection" },
    h("div", { class: "head" }, h("h2", {}, book.name),
      h("div", { class: "acts" }, book.writable && button("Rename", rename, small), button("Share link", () => share(book), small),
        [["JSON", "json"], ["Markdown", "md"], ["ZIP", "zip"]].map(([label, format]) =>
          anchor(`Export ${label}`, `/api/v1/collections/${book.id}/export?format=${format}`, { cls: "btn small", icon: "down" })))),
    tabs("Show receptions", views.map((view) =>
      [`${view[0]} (${book.items.filter(view[2]).length})`, collectionLink(book.id, view[1]), view === current])),
    rows.length ? h("ol", {}, rows) : note(book.items.length ? "No items in this view." : "This collection is empty."),
    h("div", { class: "acts" }, anchor("Find items in Search", link("search")),
      book.writable && button("Delete collection", remove, { cls: "small" })));
}

export default {
  title: "Collections", styles: true,
  render(view, ctx) {
    const id = ctx.filters.id?.[0];
    library(view, ctx, "Keep items in order with the evidence for each one.",
      id && anchor("All collections", link("collections")),
      (signal) => get(id ? `/collections/${encodeURIComponent(id)}` : "/collections", {}, signal),
      (data) => id ? detail(ctx, data) : index(ctx, data));
  },
  resume: (view) => view.refresh(),
  leave: stopSound,
};

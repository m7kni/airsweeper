// A search-copy type and a dated entry can have the same label and different evidence.
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { addToBook, entryLink, library, listen, stopSound } from "../core/collections.js";
import { edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { edited, itemLink, notice } from "../core/editing.js";
import { count, mhz } from "../core/format.js";
import { anchor, badge, button, facts, field, note } from "../core/parts.js";
import { rememberFilters } from "../core/router.js";
import { region } from "../core/states.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const endpoint = (id) => `/catalogue/${encodeURIComponent(id)}`;
const file = (id) => `/api/v1/catalogue/files/${encodeURIComponent(id)}`;
const small = { cls: "small" };
const label = (row) => row.personal.name || row.name;
const guide = "Type guide";
const source = (row) => row.source || guide;
const shown = (row) => row.type ? `${count(row.count)} receptions` : `${count(row.count)} sightings`;
const loading = () => note("Counts may be incomplete while the viewer indexes recordings.");
const pairs = (values) => [...new Set(values.filter(Boolean))].sort().map((v) => [v, v]);
const sort = {
  __proto__: null,
  count: (a, b) => b.count - a.count,
  recent: (a, b) => (b.last || "").localeCompare(a.last || ""),
  strength: (a, b) => (b.strength ?? -Infinity) - (a.strength ?? -Infinity),
};

function matchesQuery(entry, query, frequency) {
  const text = [label(entry), entry.name, entry.slug, entry.type, entry.personal.note,
    entry.description, entry.where, entry.keywords];
  if (text.join(" ").toLowerCase().includes(query)) return true;
  if (!/^\d/.test(frequency)) return false;
  return [entry.low_hz, entry.high_hz].some((hz) => Number.isFinite(hz)
    && (`${hz} hz`.includes(frequency) || mhz(hz).toLowerCase().includes(frequency)));
}

function index(ctx, { entries, loading: pending }) {
  const summary = h("p", { role: "status", class: "quiet" });
  const list = h("div", { class: "type-grid" });
  const choice = (title, name, options) => field(title, { name, options, value: ctx.filters[name]?.[0] });
  const filters = h("form", { class: "card", on: { input: draw, submit: (e) => { e.preventDefault(); draw(); } } },
    h("div", { class: "controls" },
      field("Find a signal", { name: "q", type: "search", value: ctx.filters.q?.[0], placeholder: "Name, note or frequency" }),
      choice("Catalogue", "source", [["", "All catalogues"], ...pairs(entries.map(source))]),
      choice("Show", "show", [["", "Everything"], ["star", "Favourites"], ["heard", "Heard here"], ["audio", "With recordings"], ["unlinked", "Needs a match"]]),
      choice("Order", "order", [["name", "Name"], ["count", "Most heard"], ["recent", "Newest"], ["strength", "Strongest"]]),
      anchor("Reset", link("catalogue"))),
    h("details", { open: !!(ctx.filters.band || ctx.filters.level || ctx.filters.category) },
      h("summary", {}, "Band, kind and certainty"),
      h("div", { class: "controls" },
        choice("Band", "band", [["", "All bands"], ...pairs(entries.flatMap((e) => e.bands || []))]),
        choice("Kind", "category", [["", "All kinds"], ...pairs(entries.map((e) => e.category))]),
        choice("Certainty", "level", [["", "All levels"], ...pairs(entries.map((e) => e.certainty))]))), summary);
  function draw() {
    const form = Object.fromEntries(new FormData(filters));
    const { q, source: origin, show, order, category, band, level } = form;
    rememberFilters(ctx, { ...form, order: order === "name" ? "" : order });
    const query = q.trim().toLowerCase();
    const frequency = query.replace(/(\d)[,\s](?=\d{3}\b)/g, "$1");
    const matches = entries.filter((e) =>
      (!origin || source(e) === origin) && (!category || e.category === category)
      && (!band || e.bands?.includes(band)) && (!level || e.certainty === level)
      && (show !== "star" || e.personal.favourite) && (show !== "heard" || e.count)
      && (show !== "audio" || e.audio) && (show !== "unlinked" || e.unlinked)
      && matchesQuery(e, query, frequency));
    matches.sort((a, b) => sort[order]?.(a, b) || label(a).localeCompare(label(b)));
    summary.textContent = matches.length ? `${count(matches.length)} entries` : "No matching entries. Try removing a filter.";
    list.replaceChildren(...matches.map((e) => h("article", { class: "card" },
      h("div", { class: "acts" }, h("h2", {}, anchor(label(e), entryLink(e.id), { cls: "" })),
        e.personal.favourite && badge("Favourite", { icon: "star" })),
      h("p", { class: "small quiet" }, [source(e), e.where, e.certainty].filter(Boolean).join(" · ")),
      h("p", { class: "intro" }, e.personal.note || e.description),
      h("div", { class: "acts small" }, h("b", { class: "num" }, shown(e)), e.audio && badge("Audio"),
        e.unlinked > 0 && badge(`${e.unlinked} to match`)))));
  }
  draw();
  return h("div", {}, pending && loading(), filters, list);
}

async function save(row, extra) {
  const reply = await send("POST", endpoint(row.id), { ...row.personal, ...extra });
  notice(reply.change);
  edited();
}

function owner(row) {
  const { name, favourite, note: text } = row.personal;
  const star = async () => {
    try { await save(row, { favourite: !favourite }); } catch (error) { toast(error.message); }
  };
  const change = () => edit({
    title: "Name and note",
    body: [field("Your name for this signal", { name: "name", value: name, maxlength: 300, placeholder: row.name }),
      field("Your note", { name: "note", value: text, rows: 4, maxlength: 8000 })],
    onSave: (values) => save(row, values),
  });
  return [text && note(text), row.writable ? h("div", { class: "acts" },
    button("Favourite", star, { ...small, pressed: favourite, icon: "star" }),
    button("Name and note", change, small),
    button("Add to collection", () => addToBook({ entry: row.id }), small))
    : favourite && badge("Favourite", { icon: "star" })];
}

function pickItem(confirm) {
  const results = h("div", { role: "status" });
  const query = field("Search items", { name: "q", type: "search", placeholder: "Words or filters" });
  const input = query.querySelector("input");
  let request;
  let matches = [];
  function clear() {
    request?.abort();
    matches = [];
    results.replaceChildren();
  }
  async function search() {
    clear();
    const { signal } = request = new AbortController();
    results.textContent = "Searching…";
    try {
      const { items } = await get("/search", { q: input.value, limit: 25, filter: JSON.stringify({ routine: true }) }, signal);
      if (signal.aborted) return;
      matches = items;
      results.replaceChildren(h("p", {}, items.length ? "Up to 25 matches. Narrow the search if needed." : "No matching items."),
        ...items.map((item, i) => h("p", {}, h("label", {}, h("input", { type: "radio", name: "pick", value: i, required: true }),
          ` ${full(item.t)} · ${mhz(item.freq_hz)} · ${item.title || item.type} · ${item.recording.slice(0, 8)}`), " ",
          h("a", { href: itemLink(item), target: "_blank", rel: "noopener" }, "Inspect item"))));
    } catch (error) { if (!signal.aborted) results.textContent = error.message; }
  }
  input.addEventListener("input", clear);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); search(); }
  });
  const box = edit({
    title: "Match this example",
    body: [note("Check the original recording first. A similar time and frequency alone cannot prove a match."),
      query, button("Find items", search), results], save: "Confirm match",
    onSave: ({ pick }) => {
      if (!matches[pick]) throw new Error("Select a matching item first.");
      const { key, recording } = matches[pick];
      return confirm({ key, recording });
    },
  });
  box.addEventListener("close", clear, { once: true });
  search();
}

function review(row, index) {
  const { links } = row.personal;
  const item = links[index];
  const choose = () => pickItem((place) => save(row, { links: { ...links, [index]: place } }));
  const clear = async () => {
    const keep = { ...links };
    delete keep[index];
    try { await save(row, { links: keep }); } catch (error) { toast(error.message); }
  };
  return h("div", { class: "acts" },
    row.missing?.includes(String(index)) ? badge("Matched item missing", { tone: "bad" })
      : item ? anchor("Open matched item", itemLink(item)) : badge("Needs a match"),
    row.writable && (item ? button("Remove match", clear, small) : button("Match to item", choose, small)));
}

function image(src, alt) {
  const error = h("span", { hidden: true, class: "problem" }, "Picture unavailable.");
  const img = h("img", { alt, loading: "lazy", src, on: { error: () => { img.hidden = true; error.hidden = false; } } });
  return h("figure", {}, h("a", { href: src, target: "_blank", rel: "noopener" }, img, error), h("figcaption", { class: "small quiet" }, alt));
}

const pictures = [["long", "Whole channel"], ["burst", "One burst"], ["eye", "Eye diagram"]];
const downloads = [["iq", "Channel samples"], ["iqmeta", "Channel metadata"], ["clip", "Burst samples"], ["clipmeta", "Burst metadata"], ["audio", "Audio"], ["thumb", "Thumbnail"]];

function example(row, { files, caption, pinned, hz }, i) {
  const title = `Example ${i + 1}${hz ? " · " + mhz(hz) : ""}`;
  return h("section", { class: "card", "data-key": `example-${i}` },
    h("div", { class: "head" }, h("h2", {}, title), pinned && badge("Pinned in the original")),
    caption && h("p", {}, caption),
    h("div", { class: "acts" }, files.audio && listen(file(files.audio), title),
      hz && anchor("Search this frequency", link("search", { filters: { freq: hz, routine: "yes" } }), small), review(row, i)),
    pictures.map(([key, name]) => files[key] && image(file(files[key]), name)),
    Object.keys(files).length ? h("details", {}, h("summary", {}, "Download originals"),
      h("div", { class: "acts" }, downloads.map(([key, name]) => files[key] && h("a", { class: "btn small", download: true, href: file(files[key]) }, name))),
      files.iq && h("p", { class: "small quiet" }, "Keep both SigMF files together. Open the metadata in GNU Radio or load the samples and their sample rate in inspectrum."),
      row.downloads?.helper && h("a", { href: file(row.downloads.helper), download: true }, "GNU Radio helper"))
      : h("p", { class: "quiet" }, "No recording or picture was kept."));
}

function recent(row, ctx) {
  const filters = { type: row.type, routine: "yes" };
  const examples = region({ ...ctx, address: { filters: {} } }, {
    load: (signal) => get("/search", { filter: JSON.stringify({ types: [row.type], routine: true }), limit: 3 }, signal),
    show: ({ items }) => h("ul", { class: "plain" }, items.map((item) =>
      h("li", {}, anchor(full(item.t), itemLink(item), { cls: "btn link" }), mhz(item.freq_hz),
        anchor("See the signal", link("workbench", { filters: { key: item.key, recording: item.recording } }), small)))),
  });
  if (row.count) examples.reload();
  return h("section", { class: "card" }, h("h2", {}, "Heard here"),
    h("p", {}, shown(row), ", including copies and routine frames."), row.loading && loading(), row.count > 0 && examples.node,
    anchor("All in Search", link("search", { filters }), { cls: "btn main", icon: "search" }));
}

// Only curated type-guide pages. No remote previews or viewer data in the link.
const sigid = new Map([
  ["dmr", "Digital_Mobile_Radio_(DMR)"],
  ["aprs", "Automatic_Packet_Reporting_System_(APRS)"],
  ["pocsag", "POCSAG"],
]);

function detail(ctx, row) {
  const page = !row.source && sigid.get(row.type);
  const when = (t) => !t || !Number.isFinite(Date.parse(t)) ? t : full(t);
  const where = [source(row), row.where, row.certainty, row.source && row.count && shown(row)].filter(Boolean).join(" · ");
  const demo = `/api/v1${endpoint(row.id)}/example`;
  return h("div", { class: "catalogue-entry" }, h("div", { class: "two" },
    h("div", {}, h("section", { class: "card" }, h("h2", {}, label(row)),
      h("p", { class: "quiet small" }, where),
      row.personal.name && row.personal.name !== row.name && h("p", {}, row.name),
      h("p", {}, row.description), row.reason && h("p", { class: "quiet" }, row.reason),
      page && h("p", {}, h("a", { href: `https://www.sigidwiki.com/wiki/${page}`, target: "_blank", rel: "noopener noreferrer" }, "Open SigIDWiki (external)")),
      owner(row)),
      row.type && recent(row, ctx)),
    h("section", { class: "card" }, h("h2", {}, "Measurements"),
      facts([["First heard", when(row.first)], ["Last heard", when(row.last)], ...Object.entries(row.measurements || {})]),
      row.methods?.length > 0 && h("details", {}, h("summary", {}, "How it was identified"),
        row.methods.map((method) => h("p", {}, method))))),
    row.illustrated && h("section", { class: "card" }, h("h2", {}, "Invented example"),
      h("p", {}, "The picture shows frequency over time. Listen to the changes in frequency."),
      image(demo + ".png", "Signal pattern"), listen(demo + ".wav", "Invented example")),
    row.examples.map((e, i) => example(row, e, i)),
    !row.examples.length && !row.illustrated && h("p", { class: "quiet" }, "No illustration or recording was supplied."));
}

export default {
  title: "Catalogue", styles: true,
  render(view, ctx) {
    const entry = ctx.filters.entry?.[0];
    library(view, ctx, entry ? "Signal details and examples." : "Explore signal types. Each saved catalogue keeps its original counts.",
      entry ? anchor("All entries", link("catalogue")) : anchor("Export JSON", "/api/v1/catalogue?export=1", { icon: "down" }),
      (signal) => get(entry ? endpoint(entry) : "/catalogue", {}, signal),
      (data) => entry ? detail(ctx, data) : index(ctx, data));
  },
  resume: (view) => view.refresh(),
  leave: stopSound,
};

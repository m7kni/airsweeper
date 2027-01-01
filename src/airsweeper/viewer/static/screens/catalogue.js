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
const PAGE_SIZE = 48;
const measurements = [["frequency", "Frequency (Hz)", 1000], ["bandwidth", "Bandwidth (Hz)", 500],
  ["acf", "Autocorrelation period (ms)", 0.1]];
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
  return [entry.low_hz, entry.high_hz, ...(entry.artemis?.frequency || [])].some((hz) => Number.isFinite(hz)
    && (`${hz} hz`.includes(frequency) || mhz(hz).toLowerCase().includes(frequency)));
}

// Never merge the type guide with observed examples or merge by display name alone.
function duplicates(entries) {
  const groups = new Map();
  for (const row of entries) {
    const slug = row.slug?.startsWith(`reference:artemis:${row.source}:`)
      ? `artemis:${row.slug.split(":").at(-1)}` : row.slug;
    const key = row.source && slug ? JSON.stringify([slug, row.name, row.category]) : row.id;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(row);
  }
  return [...groups.values()];
}

function card(variants, grouped) {
  const [e] = variants;
  const thumbnail = variants.find((row) => row.thumbnail)?.thumbnail;
  return h("article", { class: "card" },
    h("div", { class: "acts" }, h(grouped ? "h3" : "h2", {}, anchor(label(e), entryLink(e.id), { cls: "" })),
      variants.some((row) => row.personal.favourite) && badge("Favourite", { icon: "star" })),
    variants.length > 1 && h("div", { class: "acts small", role: "group", "aria-label": "Catalogue sources" },
      variants.map((row) => anchor(source(row), entryLink(row.id), { cls: "badge" }))),
    h("p", { class: "small quiet" }, [variants.length === 1 && source(e), e.where, e.certainty].filter(Boolean).join(" · ")),
    thumbnail && h("img", { alt: `${label(e)} preview`, loading: "lazy", src: file(thumbnail),
      on: { error: ({ currentTarget }) => { currentTarget.hidden = true; } } }),
    h("p", { class: "intro" }, e.personal.note || e.description),
    h("div", { class: "acts small" }, h("b", { class: "num" }, shown(e)), variants.some((row) => row.audio) && badge("Audio"),
      e.unlinked > 0 && badge(`${e.unlinked} to match`)));
}

function index(ctx, { entries, loading: pending }) {
  const summary = h("p", { role: "status", class: "quiet" });
  const list = h("div", { class: "catalogue-pages" });
  let page = Number(ctx.filters.page?.[0]) || 1;
  const previous = button("Previous page", () => { page--; draw(); if (previous.disabled) next.focus(); });
  const next = button("Next page", () => { page++; draw(); if (next.disabled) previous.focus(); });
  const pager = h("nav", { class: "acts", "aria-label": "Catalogue pages" }, previous, next);
  const choice = (title, name, options) => field(title, { name, options, value: ctx.filters[name]?.[0] });
  const references = entries.filter((entry) => entry.artemis);
  const numeric = (title, name, value) => field(title, { name, value, type: "number", min: 0, step: "any" });
  const artemis = references.length ? h("details", { open: !!(ctx.filters.modulation || measurements.some(([key]) => ctx.filters[key])) },
    h("summary", {}, "Artemis measurements"), h("div", { class: "controls" },
      measurements.map(([name, title, tolerance]) => h("div", {},
        numeric(title, name, ctx.filters[name]?.[0]),
        numeric(`${title} tolerance (±)`, `${name}_tol`, ctx.filters[`${name}_tol`]?.[0] ?? tolerance))),
      choice("Modulation", "modulation", [["", "All modulations"], ...pairs(references.flatMap((e) => e.artemis.modulation || []))]))) : null;
  function reset() { page = 1; draw(); }
  const filters = h("form", { class: "card catalogue-filters", on: { input: reset, submit: (e) => { e.preventDefault(); reset(); } } },
    field("Find a signal", { name: "q", type: "search", value: ctx.filters.q?.[0], placeholder: "Name, note or frequency" }),
    h("div", { class: "controls" },
      choice("Catalogue", "source", [["", "All catalogues"], ...pairs(entries.map(source))]),
      choice("Show", "show", [["", "Everything"], ["star", "Favourites"], ["heard", "Heard here"], ["audio", "With recordings"], ["unlinked", "Needs a match"]]),
      choice("Order", "order", [["name", "Name"], ["count", "Most heard"], ["recent", "Newest"], ["strength", "Strongest"]]),
      choice("Direction", "direction", [["", "Default"], ["asc", "Ascending"], ["desc", "Descending"]]),
      choice("Group by", "group", [["", "No grouping"], ["family", "Family"], ["band", "Band"]]),
      anchor("Reset", link("catalogue"))),
    h("details", { open: !!(ctx.filters.band || ctx.filters.level || ctx.filters.category) },
      h("summary", {}, "Band, kind and certainty"),
      h("div", { class: "controls" },
        choice("Band", "band", [["", "All bands"], ...pairs(entries.flatMap((e) => e.bands || []))]),
        choice("Kind", "category", [["", "All kinds"], ...pairs(entries.map((e) => e.category))]),
        choice("Certainty", "level", [["", "All levels"], ...pairs(entries.map((e) => e.certainty))]))), artemis, summary);
  function draw() {
    const form = Object.fromEntries(new FormData(filters));
    const { q, source: origin, show, order, direction, group, category, band, level } = form;
    const query = q.trim().toLowerCase();
    const frequency = query.replace(/(\d)[,\s](?=\d{3}\b)/g, "$1");
    const matches = duplicates(entries.filter((e) =>
      (!origin || source(e) === origin) && (!category || e.category === category)
      && (!form.modulation || e.artemis?.modulation?.includes(form.modulation))
      && measurements.every(([key, , tolerance]) => !form[key] || e.artemis?.[key]?.some((value) =>
        Math.abs(value - Number(form[key])) <= Number(form[`${key}_tol`] || tolerance)))
      && (!band || e.bands?.includes(band)) && (!level || e.certainty === level)
      && (show !== "star" || e.personal.favourite) && (show !== "heard" || e.count)
      && (show !== "audio" || e.audio) && (show !== "unlinked" || e.unlinked)
      && matchesQuery(e, query, frequency)));
    const compare = (a, b) => {
      const reverse = order === "name" ? direction === "desc" : direction === "asc";
      return (reverse ? -1 : 1) * (sort[order]?.(a, b) || label(a).localeCompare(label(b))) || a.id.localeCompare(b.id);
    };
    for (const variants of matches) variants.sort(compare);
    const section = (e) => group === "band" ? e.bands?.join(", ") || "Band not recorded"
      : group === "family" ? e.family || e.category || "Family not recorded" : "";
    matches.sort(([a], [b]) => section(a).localeCompare(section(b)) || compare(a, b));
    const pages = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
    page = Math.max(1, Math.min(Math.trunc(page), pages));
    const start = (page - 1) * PAGE_SIZE;
    for (const [key, , tolerance] of measurements) {
      if (!form[key] || form[`${key}_tol`] === String(tolerance)) delete form[`${key}_tol`];
    }
    rememberFilters(ctx, { ...form, order: order === "name" ? "" : order, page: page > 1 ? page : "" });
    pager.hidden = pages === 1;
    previous.disabled = page === 1;
    next.disabled = page === pages;
    summary.textContent = matches.length
      ? `${count(start + 1)} to ${count(Math.min(start + PAGE_SIZE, matches.length))} of ${count(matches.length)} entries`
      : "No matching entries. Try removing a filter.";
    const sections = new Map();
    for (const variants of matches.slice(start, start + PAGE_SIZE)) {
      const heading = section(variants[0]);
      if (!sections.has(heading)) sections.set(heading, []);
      sections.get(heading).push(card(variants, heading));
    }
    list.replaceChildren(...[...sections].map(([heading, cards]) => h("section", {},
      heading && h("h2", {}, heading), h("div", { class: "type-grid" }, cards))));
  }
  draw();
  return h("div", {}, pending && loading(), filters, pager, list);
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
      hz && anchor("Search this frequency", link("search", { filters: { freq: hz, routine: "yes" } }), small), !row.artemis && review(row, i)),
    pictures.map(([key, name]) => files[key] && image(file(files[key]), name)),
    Object.keys(files).length ? h("details", {}, h("summary", {}, "Download originals"),
      h("div", { class: "acts" }, downloads.map(([key, name]) => files[key] && h("a", { class: "btn small", download: true, href: file(files[key]) }, name))),
      files.iq && h("p", { class: "small quiet" }, "Keep both SigMF files together. Open the metadata in GNU Radio or load the samples and their sample rate in inspectrum."),
      row.downloads?.helper && h("a", { href: file(row.downloads.helper), download: true }, "GNU Radio helper"))
      : h("p", { class: "quiet" }, "No recording or picture was kept."));
}

const hasPreview = ({ files }) => files.audio || files.long || files.burst || files.thumb;

// Ask only when opened. The index carries only a preview id, no file locations or sample bytes.
function compareExamples(ctx, row) {
  const content = h("div"), panels = h("div", { class: "two" });
  const box = h("details", { class: "card" }, h("summary", {}, "Compare examples"), content, panels);
  let request;
  function side(entry) {
    const title = label(entry), demo = `/api/v1${endpoint(entry.id)}/example`;
    const options = entry.examples.filter(hasPreview);
    const picture = h("div");
    function show(index) {
      stopSound(picture);
      const { files = {}, caption } = options[index] || {};
      const shape = files.long || files.burst || files.thumb;
      const src = shape ? file(shape) : entry.illustrated && `${demo}.png`;
      const audio = files.audio ? file(files.audio) : entry.illustrated && `${demo}.wav`;
      picture.replaceChildren(h("p", {}, caption || ""),
        src ? image(src, `${title} waterfall`) : note("No waterfall supplied."),
        ...(audio ? listen(audio, `${title} audio`) : [note("No audio supplied.")]));
    }
    show(0);
    return h("section", {}, h("h3", {}, title), h("p", { class: "quiet" }, source(entry)),
      options.length > 1 && field(`${title} example`, { options: options.map((e, i) => [i, e.caption || i + 1]),
        on: { change: (event) => show(event.target.value) } }), picture);
  }
  async function choose(id) {
    request?.abort();
    request = new AbortController();
    const signal = AbortSignal.any([request.signal, ctx.signal]);
    stopSound(panels);
    panels.replaceChildren();
    if (!id) return;
    try {
      const second = await get(endpoint(id), {}, signal);
      if (!signal.aborted) panels.replaceChildren(side(row), side(second));
    } catch (error) { if (!signal.aborted) panels.replaceChildren(note(error.message)); }
  }
  box.addEventListener("toggle", async () => {
    request?.abort();
    stopSound(box);
    panels.replaceChildren();
    content.replaceChildren();
    if (!box.open) return;
    request = new AbortController();
    const signal = AbortSignal.any([request.signal, ctx.signal]);
    try {
      const { entries } = await get("/catalogue", {}, signal);
      if (signal.aborted) return;
      const others = entries.filter((one) => one.id !== row.id && (one.preview || one.illustrated));
      if (!others.length) return content.append(note("No other examples are available."));
      content.append(field("Compare with", { "aria-label": "Compare with",
        options: [["", "Choose a signal"], ...others.map((one) => [one.id, `${label(one)} · ${source(one)}`])],
        on: { change: (event) => choose(event.target.value) } }));
    } catch (error) { if (!signal.aborted) content.replaceChildren(note(error.message)); }
  });
  return box;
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
      row.warnings?.length > 0 && h("p", {}, "Sightings with warnings: ",
        row.warnings.map((w) => `${w.label}: ${count(w.count)}`).join(" · ")),
      facts([["First heard", when(row.first)], ["Last heard", when(row.last)], ...Object.entries(row.measurements || {})]),
      row.methods?.length > 0 && h("details", {}, h("summary", {}, "How it was identified"),
        row.methods.map((method) => h("p", {}, method))))),
    (row.illustrated || row.examples.some(hasPreview)) ? compareExamples(ctx, row) : null,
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

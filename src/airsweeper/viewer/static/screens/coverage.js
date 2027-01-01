import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { h } from "../core/dom.js";
import { count } from "../core/format.js";
import { anchor, button, check, field, note } from "../core/parts.js";
import { dateOf, full, zone, zoneLabel } from "../core/time.js";
import { orderedTable } from "./recordings/ordered_table.js";
import { speechProgress } from "./shared/speech.js";

const usd = (maximumFractionDigits) => new Intl.NumberFormat("en-GB", {
  style: "currency", currency: "USD", currencyDisplay: "narrowSymbol", maximumFractionDigits,
});
const cents = usd(2), fractions = usd(8);
const money = (value) => (value > 0 && value < 0.01 ? fractions : cents).format(value);

// The archive-wide accounting tables have fixed UTC dates. The selected day's hours use the header zone.
const instant = (value) => {
  const ms = value && Date.parse(value.replace(" ", "T").replace(/[+-]\d{2}$/, "$&:00"));
  return Number.isFinite(ms) ? ms : null;
};
const stamp = (value, absent = "Not yet") => {
  const ms = instant(value);
  return ms === null ? absent : full(ms);
};

function table(title, rows, loading) {
  const heading = h("h2", {}, title);
  const section = { class: "card", "aria-label": title };
  if (!rows.length) return h("section", section, heading,
    h("p", { class: "quiet" }, loading ? "Waiting for the coverage totals." : "No eligible text with these settings."));
  const grid = orderedTable(title, [
    ...[["Date (UTC)", "day"], ["Field", "field"], ["Model", "model"]].map(([label, key]) => ({
      label, order: (r) => r[key], cell: (r) => r[key],
    })),
    ...[["Possible", "possible"], ["Searchable", "ready"], ["Waiting", "waiting"], ["Failed", "failed"]].map(([label, key]) => ({
      label, order: (r) => r[key], num: true, cell: (r) => count(r[key]),
    })),
    { label: "Last update", order: (r) => instant(r.updated), cell: (r) => stamp(r.updated) },
  ]);
  const info = h("p", { class: "quiet small", role: "status" });
  const picked = { field: "", model: "", status: "" };
  const change = (key) => ({ target }) => {
    picked[key] = target.value;
    grid.filter((r) => (!picked.field || r.field === picked.field) && (!picked.model || r.model === picked.model)
      && (!picked.status || r[picked.status] > 0));
    info.textContent = grid.count ? `${count(grid.count)} of ${count(rows.length)} coverage rows shown.` : "No coverage rows match these filters.";
  };
  const options = (key) => [["", "Any"], ...[...new Set(rows.map((r) => r[key]))].sort().map((value) => [value, value])];
  grid.add(rows);
  return h("section", section, heading,
    h("div", { class: "controls" },
      field("Status", { options: [["", "Any"], ["waiting", "Has waiting"], ["failed", "Has failures"]], on: { change: change("status") } }),
      field("Field", { options: options("field"), on: { change: change("field") } }),
      field("Model", { options: options("model"), on: { change: change("model") } })),
    info, grid.node);
}

function choices(data, run, changed) {
  const { enabled, speech, allowed, daily, editable, configured } = data;
  const save = (event) => {
    event.preventDefault();
    const form = new FormData(event.target);
    run("settings", { server: true, enabled: form.has("enabled"), speech: form.has("speech"), allowed: form.getAll("type"), daily: Number(form.get("daily")) });
  };
  return h("form", { class: "card", on: { submit: save, input: changed } }, h("h2", {}, "Meaning settings"),
    h("fieldset", { disabled: !editable || !configured },
      h("legend", {}, "Only allow these types"),
      h("div", { class: "acts" }, data.types.map((type) => check(type.toUpperCase(), { name: "type", value: type, checked: allowed.includes(type) }))),
      check("Include transcripts, even short English sentences from calls with unknown privacy", { name: "speech", checked: speech }),
      check("Enable meaning search and sending typed words", { name: "enabled", checked: enabled }),
      h("div", { class: "controls" }, field("Daily token limit", { name: "daily", value: daily, type: "number", min: 1, max: data.maximum, required: true }),
        h("button", { class: "btn" }, "Save and estimate"))),
    enabled && editable && button("Turn off meaning search", () => run("settings", { enabled: false, speech, allowed, daily })),
    h("small", { class: "quiet" }, !configured ? "Set up the embedding server in the settings file first."
      : editable ? "Saving sends no text. Check the estimate before indexing." : "Read only. Set up editing to change these settings."));
}

function summary(data, run, filters) {
  const { enabled, speech, allowed, preview, editable, daily, spent, dollars, left, price } = data;
  const cost = (tokens) => money(tokens * price / 1e6);
  return h("section", { class: "card" }, h("h2", {}, `Search by meaning is ${enabled ? "on" : "off"}`),
    h("p", {}, `${data.model} · ${count(data.dimensions)} dimensions · ${money(price)} per million tokens`),
    h("p", {}, `Indexing sends plain sentences from checked messages${speech ? " and eligible call transcripts" : ""} from ${allowed.join(", ") || "no types"}. Text can include numbers, names, addresses and health details.`),
    note("Encrypted and protected items, position reports, recordings and metadata stay here. The sender checks for test pages, coordinates, links and email addresses."),
    note("When enabled, Search in Meaning mode sends new query words to the configured server. Filters stay here."),
    h("h3", {}, data.loading ? "Estimate pending" : `Next batch: ${count(preview.count)} distinct passages`),
    h("p", { class: "quiet" }, `${money(dollars)} spent or reserved in total · ${money(left)} left. Today (UTC) ${cost(spent)} of ${cost(daily)} used (${count(spent)} of ${count(daily)} tokens).`,
      preview.tokens ? ` Estimated cost for ${count(preview.tokens)} ${preview.tokens === 1 ? "token" : "tokens"} is ${cost(preview.tokens)}.` : ""),
    preview.too_long && note("Some passages are too long for the daily token limit. They will stay unindexed unless you raise it."),
    h("div", { class: "acts" }, button("Send batch for indexing", () => run("index", { quote: preview.quote }), { cls: "main", disabled: !enabled || !editable || !data.configured || !preview.count }),
      anchor("Back to search", link("search", { filters }))));
}

function coverageTable(title, headings, rows) {
  return h("table", { "aria-label": title },
    h("thead", {}, h("tr", {}, headings.map((label) => h("th", { scope: "col" }, label)))),
    h("tbody", {}, rows.map(([name, ...values]) => h("tr", {},
      h("th", { scope: "row" }, name), values.map((value) => h("td", {}, value))))));
}

function vectorIndex(replica) {
  const { matched, orphaned, incompatible = 0, health_as_of: asOf, model_health: models, passages } = replica;
  const missing = passages && Object.values(passages).some((row) => row.matched < row.possible);
  const measured = instant(asOf);
  const minutes = measured === null ? 0 : Math.floor((Date.now() - measured) / 60_000);
  return h("section", { class: "card scroll" }, h("h2", {}, "Shared vector index"),
    h("p", {}, "Indexing and typed queries share one budget with the listener."),
    asOf && h("p", { class: "quiet" }, "Whole index as of ", h("time", { datetime: asOf }, stamp(asOf)),
      minutes > 0 ? ` · ${count(minutes)} min ago` : ""),
    minutes >= 6 && note("The last whole-index count may be out of date. Refresh coverage to check again."),
    replica.health_pending && note("Waiting for the viewer worker’s first whole-index count."),
    passages && h("div", {},
      h("p", {}, `${count(matched)} matched vectors`, orphaned != null && ` · ${count(orphaned)} orphaned (no matching current passage)`),
      incompatible > 0 && h("p", { class: "quiet" }, `${count(incompatible)} vectors share a passage hash but have no matching model and dimensions.`),
      replica.vectors_sampled && note("Vector counts cover a sample by hash, not the whole index."),
      replica.passages_sampled && note("Only a sample of passages was checked. Unmatched vectors cannot be classified against this sample."),
      missing && note("Some current passages have no compatible vector."),
      h("p", { class: "quiet" }, "Retained vectors can be cached queries or older passages. They do not mean current text is missing."),
      coverageTable("Passage coverage", ["Passage kind", "With a matching vector", "Distinct passages", "Coverage"],
        Object.entries(passages).map(([kind, row]) => [kind === "message" ? "Message" : "Transcript",
          count(row.matched), count(row.possible), row.percent == null ? "Not applicable" : `${count(row.percent)}%`])),
      h("p", { class: "quiet" }, "Coverage can use any compatible model, not necessarily the one used for meaning search.")),
    models?.length ? coverageTable("Vector coverage by model", ["Model", "Matched", "Orphaned", "Incompatible"],
      models.map((model) => [model.dimensions == null ? model.name : `${model.name} (${count(model.dimensions)} dimensions)`,
        count(model.matched), count(model.orphaned), count(model.incompatible)])) : !asOf && h("div", {},
      replica.as_of && h("small", { class: "quiet" }, replica.as_of === "pending" ? "Waiting for the viewer worker." : `Stored totals counted ${stamp(replica.as_of)}.`),
      replica.models.map((model) => h("p", {}, `${model.name} (${count(model.dimensions)} dimensions): ${model.texts == null ? "Pending" : count(model.texts)} stored vectors`))));
}

function hourly(day, select, signal) {
  const title = "Searchable text by recording hour";
  const status = h("p", { class: "quiet", role: "status" });
  const result = h("div", { class: "scroll" });
  let request = 0;
  async function show(value) {
    const id = ++request;
    const current = () => !signal.aborted && id === request;
    status.textContent = "Checking recording hours…";
    result.replaceChildren();
    try {
      const data = await get("/coverage/gaps", { day: value, zone: zone() }, signal);
      if (!current()) return;
      status.textContent = data.loading ? "Waiting for the viewer worker. Refresh coverage to check again."
        : !data.rows ? "Hourly coverage is not available from this viewer."
        : !data.rows.length ? "No messages or calls counted on this date." : "";
      if (data.rows?.length) result.append(h("table", { "aria-label": title },
        h("thead", {}, h("tr", {}, [`Recording hour (${zoneLabel()})`, "Ready", "Unready"].map((label) => h("th", { scope: "col" }, label)))),
        h("tbody", {}, data.rows.map(({ start, end, ready, unready }) => h("tr", {},
          h("th", { scope: "row" }, h("time", { datetime: start },
            anchor(zone() === "UTC" ? start.replace("T", " ").replace(/Z$/, " UTC") : stamp(start),
              link("search", { filters: { from: start, to: end, kind: ["message", "call"] } }), { cls: "" }))),
          h("td", {}, count(ready)), h("td", {}, count(unready)))))));
    } catch (error) {
      if (current()) status.textContent = error.message;
    }
  }
  const form = h("form", { class: "controls", on: { submit: (event) => {
    event.preventDefault();
    const value = new FormData(event.currentTarget).get("day");
    select(value);
    show(value);
  } } },
    field(`Recording date (${zoneLabel()})`, { type: "date", name: "day", value: day, required: true }),
    h("button", { class: "btn" }, "Show hours"));
  show(day);
  return h("section", { class: "card" }, h("h2", {}, title),
    h("p", { class: "quiet" }, "Unready messages and calls have no searchable text yet. Some may never yield text."), form, status, result);
}

function render(view, ctx) {
  const status = h("div", { role: "status" });
  const content = h("div");
  const speech = h("div");
  const refresh = button("Refresh coverage", () => run());
  const warning = h("div", { role: "status" });
  let batch, draft, hourDay = ctx.place?.hourDay;
  function changed(event) {
    draft = event.currentTarget;
    batch.querySelector("button").disabled = true;
    warning.textContent = "Unsaved changes. Save to refresh the estimate.";
  }
  async function run(action, body) {
    if (content.inert) return;
    status.textContent = "Checking coverage…";
    refresh.setAttribute("aria-disabled", "true");
    content.inert = true;
    speech.replaceChildren();
    try {
      if (action) await send("POST", `/meaning/${action}`, body);
      if (action === "settings") {
        draft = null;
        warning.textContent = "";
      }
      let data = await get("/coverage", {}, ctx.signal);
      const replica = data.replica;
      speech.replaceChildren(speechProgress(data.speech_queue));
      while (data.preview.after) {
        status.textContent = "Checking older passages against the remaining allowance…";
        data = await get("/coverage", { after: data.preview.after }, ctx.signal);
      }
      status.textContent = "";
      batch = summary(data, run, ctx.address.filters);
      if (draft) batch.querySelector("button").disabled = true;
      const from = Date.parse(ctx.address.filters.from?.[0]);
      hourDay ??= (Number.isFinite(from) && dateOf(from))
        || data.rows.find((row) => ["Message", "Transcript"].includes(row.field))?.day
        || data.rows[0]?.day || dateOf(Date.now());
      const waiting = !data.enabled && data.preview.rows.some((row) => row.waiting > 0);
      const missing = data.enabled && data.preview.rows.some((row) => row.ready < row.possible);
      content.replaceChildren(...(data.loading ? [note(`Coverage is incomplete. ${count(data.counted)} of ${count(data.recordings)} recordings counted, ${count(data.failures)} failed. Waiting for the viewer worker.`)] : []),
        h("div", { class: "two" }, batch, draft || choices(data, run, changed)),
        ...(waiting ? [note("Meaning indexing is off. Eligible passages are waiting for vectors.")] : []),
        ...(missing ? [note("Some eligible passages have no vector for the selected model.")] : []),
        ...(replica ? [vectorIndex(replica)] : []),
        hourly(hourDay, (value) => { hourDay = value; ctx.remember({ hourDay }); }, ctx.signal),
        ...(data.as_of ? [h("p", { class: "quiet" }, `Oldest recording count: ${stamp(data.as_of)}. Speech changes can take a worker pass to appear.`)] : []),
        table("Exact and fuzzy search", data.rows, data.loading), table("Meaning search", data.preview.rows, data.loading));
    } catch (error) {
      if (!ctx.signal.aborted) {
        status.replaceChildren(note(error.message));
        if (!speech.firstChild) speech.replaceChildren(speechProgress());
      }
    } finally {
      content.inert = false;
      refresh.removeAttribute("aria-disabled");
    }
  }
  view.append(...ctx.head("Missing text can mean nothing was kept. Waiting and failed count work still to do.", refresh), status, warning, speech, content);
  run();
}

export default { title: "Search coverage", render };

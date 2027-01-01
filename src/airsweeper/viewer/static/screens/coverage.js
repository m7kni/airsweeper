import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { h } from "../core/dom.js";
import { estimate } from "../core/meaning.js";
import { anchor, button, check, field, note } from "../core/parts.js";

function table(title, rows, loading) {
  const headings = ["Date (UTC)", "Field", "Model", "Possible", "Searchable", "Waiting", "Failed", "Last update (UTC)"];
  return h("section", { class: "card scroll" }, h("h2", {}, title),
    rows.length ? h("table", { "aria-label": title },
      h("thead", {}, h("tr", {}, headings.map((label) => h("th", { scope: "col" }, label)))),
      h("tbody", {}, rows.map((r) => h("tr", {},
        [r.day, r.field, r.model, r.possible, r.ready, r.waiting, r.failed,
          r.updated ? new Date(r.updated).toISOString().slice(0, 19).replace("T", " ") : "Not yet"].map((v) => h("td", {}, v))))))
      : h("p", { class: "quiet" }, loading ? "Waiting for the coverage totals." : "No eligible text with these settings."));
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
  const { enabled, speech, allowed, preview, editable } = data;
  return h("section", { class: "card" }, h("h2", {}, `Search by meaning is ${enabled ? "on" : "off"}`),
    h("p", {}, `${data.model} · ${data.dimensions} dimensions · $${data.price} per million tokens`),
    h("p", {}, `Indexing sends plain sentences from checked messages${speech ? " and eligible call transcripts" : ""} from ${allowed.join(", ") || "no types"}. Text can include numbers, names, addresses and health details.`),
    note("Encrypted and protected items, position reports, recordings and metadata stay here. The sender checks for test pages, coordinates, links and email addresses."),
    note("When enabled, Search in Meaning mode sends new query words to the configured server. Filters stay here."),
    h("h3", {}, data.loading ? "Estimate pending" : `Next batch: ${preview.count} distinct passages`),
    h("p", { class: "quiet" }, estimate(preview, data)),
    preview.too_long && note("Some passages are too long for the daily token limit. They will stay unindexed unless you raise it."),
    h("div", { class: "acts" }, button("Send batch for indexing", () => run("index", { quote: preview.quote }), { cls: "main", disabled: !enabled || !editable || !data.configured || !preview.count }),
      anchor("Back to search", link("search", { filters }))));
}

function vectorIndex(replica) {
  const { matched, orphaned, documents } = replica;
  return h("section", { class: "card scroll" }, h("h2", {}, "Shared vector index"),
    h("p", {}, "Indexing and typed queries share one budget with the listener."),
    documents && h("div", {},
      h("p", {}, `${matched} matched vectors · ${orphaned} orphaned (no current document hash)`),
      replica.vectors_sampled && note(`Vector counts cover the first ${(matched + orphaned).toLocaleString()} vectors by hash, not the whole index.`),
      orphaned > (matched + orphaned) / 10 && note("More than 10% of the checked vectors have no matching document and may be stale."),
      h("p", { class: "quiet" }, "An unmatched vector can also be a cached query or an indexed passage whose text differs from the full document."),
      h("table", { "aria-label": "Document hash coverage" },
        h("thead", {}, h("tr", {}, ["Document kind", "With a matching vector", "Checked", "Coverage"].map((title) => h("th", { scope: "col" }, title)))),
        h("tbody", {}, Object.entries(documents).map(([kind, row]) => h("tr", {},
          h("th", { scope: "row" }, kind === "message" ? "Message" : "Transcript"),
          h("td", {}, row.matched), h("td", {}, row.possible), h("td", {}, row.percent == null ? "Not applicable" : `${row.percent}%`))))),
      h("p", { class: "quiet" }, `${replica.documents_sampled ? "Only the first documents by hash were checked. " : ""}A match is to any stored model, not necessarily the one used for meaning search.`)),
    replica.as_of && h("small", { class: "quiet" }, replica.as_of === "pending" ? "Waiting for the viewer worker." : `Stored totals counted ${new Date(replica.as_of).toISOString()}.`),
    replica.models.map((model) => h("p", {}, `${model.name} (${model.dimensions} dimensions): ${model.texts ?? "Pending"} stored vectors`)));
}

function hourly(day, select, signal) {
  const title = "Searchable text by recording hour";
  const status = h("p", { class: "quiet", role: "status" });
  const result = h("div", { class: "scroll" });
  let request = 0;
  async function show(value) {
    select(value);
    const id = ++request;
    const current = () => !signal.aborted && id === request;
    status.textContent = "Checking recording hours…";
    result.replaceChildren();
    try {
      const data = await get("/coverage/gaps", { day: value }, signal);
      if (!current()) return;
      status.textContent = data.loading ? "Waiting for the viewer worker. Refresh coverage to check again."
        : !data.rows ? "Hourly coverage is not available from this viewer."
        : !data.rows.length ? "No messages or calls counted on this UTC date." : "";
      if (data.rows?.length) result.append(h("table", { "aria-label": title },
        h("thead", {}, h("tr", {}, ["Recording hour (UTC)", "Ready", "Unready"].map((label) => h("th", { scope: "col" }, label)))),
        h("tbody", {}, data.rows.map(({ start, end, ready, unready }) => h("tr", {},
          h("th", { scope: "row" }, anchor(`${start.slice(0, 16).replace("T", " ")} UTC`,
            link("search", { filters: { from: start, to: end, kind: ["message", "call"] } }), { cls: "" })),
          h("td", {}, ready), h("td", {}, unready))))));
    } catch (error) {
      if (current()) status.textContent = error.message;
    }
  }
  const form = h("form", { class: "controls", on: { submit: (event) => {
    event.preventDefault();
    show(new FormData(event.currentTarget).get("day"));
  } } },
    field("Recording date (UTC)", { type: "date", name: "day", value: day, required: true }),
    h("button", { class: "btn" }, "Show hours"));
  show(day);
  return h("section", { class: "card" }, h("h2", {}, title),
    h("p", { class: "quiet" }, "Unready messages and calls have no searchable text yet. Some may never yield text."), form, status, result);
}

function render(view, ctx) {
  const status = h("div", { role: "status" });
  const content = h("div");
  const refresh = button("Refresh coverage", () => run());
  const warning = h("div", { role: "status" });
  let batch, draft, hourDay;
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
    try {
      if (action) await send("POST", `/meaning/${action}`, body);
      if (action === "settings") {
        draft = null;
        warning.textContent = "";
      }
      let data = await get("/coverage", {}, ctx.signal);
      const replica = data.replica;
      while (data.preview.after) {
        status.textContent = "Checking older passages against the remaining allowance…";
        data = await get("/coverage", { after: data.preview.after }, ctx.signal);
      }
      status.textContent = "";
      batch = summary(data, run, ctx.address.filters);
      if (draft) batch.querySelector("button").disabled = true;
      const from = Date.parse(ctx.address.filters.from?.[0]);
      hourDay ??= (Number.isFinite(from) && new Date(from).toISOString().slice(0, 10))
        || data.rows.find((row) => ["Message", "Transcript"].includes(row.field))?.day
        || data.rows[0]?.day || new Date().toISOString().slice(0, 10);
      const waiting = !data.enabled && data.preview.rows.some((row) => row.waiting > 0);
      content.replaceChildren(...(data.loading ? [note(`Coverage is incomplete. ${data.counted} of ${data.recordings} recordings counted, ${data.failures} failed. Waiting for the viewer worker.`)] : []),
        h("div", { class: "two" }, batch, draft || choices(data, run, changed)),
        ...(waiting ? [note("Meaning indexing is off. Eligible passages are waiting for vectors.")] : []),
        ...(replica ? [vectorIndex(replica)] : []),
        hourly(hourDay, (value) => { hourDay = value; }, ctx.signal),
        ...(data.as_of ? [h("p", { class: "quiet" }, `Oldest recording count: ${new Date(data.as_of).toISOString()}. Speech changes can take a worker pass to appear.`)] : []),
        table("Exact and fuzzy search", data.rows, data.loading), table("Meaning search", data.preview.rows, data.loading));
    } catch (error) {
      if (!ctx.signal.aborted) status.replaceChildren(note(error.message));
    } finally {
      content.inert = false;
      refresh.removeAttribute("aria-disabled");
    }
  }
  view.append(...ctx.head("Missing text can mean nothing was kept. Waiting and failed count work still to do.", refresh), status, warning, content);
  run();
}

export default { title: "Search coverage", render };

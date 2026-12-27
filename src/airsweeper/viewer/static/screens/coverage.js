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
  const { enabled, speech, allowed, daily, editable } = data;
  const save = (event) => {
    event.preventDefault();
    const form = new FormData(event.target);
    run("settings", { enabled: form.has("enabled"), speech: form.has("speech"), allowed: form.getAll("type"), daily: Number(form.get("daily")) });
  };
  return h("form", { class: "card", on: { submit: save, input: changed } }, h("h2", {}, "Meaning settings"),
    h("fieldset", { disabled: !editable },
      h("legend", {}, "Only allow these types"),
      h("div", { class: "acts" }, data.types.map((type) => check(type.toUpperCase(), { name: "type", value: type, checked: allowed.includes(type) }))),
      check("Also include automatic transcripts", { name: "speech", checked: speech }),
      check("Enable meaning search and sending typed words", { name: "enabled", checked: enabled }),
      h("div", { class: "controls" }, field("Daily word limit", { name: "daily", value: daily, type: "number", min: 1, max: 1000000, required: true }),
        h("button", { class: "btn" }, "Save and estimate"))),
    h("small", { class: "quiet" }, editable ? "Saving does not send text. Check the new estimate before indexing." : "Read only. Set up editing to change these settings."));
}

function summary(data, run, filters) {
  const { enabled, speech, allowed, preview, editable } = data;
  return h("section", { class: "card" }, h("h2", {}, `Search by meaning is ${enabled ? "on" : "off"}`),
    h("p", {}, `Local simulation: ${data.model}. Only checked message prose${speech ? " and automatic transcript prose" : ""} from ${allowed.join(", ") || "no types"}. No encrypted items or positions.`),
    note("Your typed words also go to the stand-in when you confirm a meaning search. Nothing goes to an outside service."),
    h("h3", {}, data.loading ? "Estimate pending" : `Next batch: ${preview.count} distinct passages`),
    !data.loading && h("p", { class: "quiet" }, estimate(preview, data)),
    h("div", { class: "acts" }, button("Send batch for indexing", () => run("index", { quote: preview.quote }), { cls: "main", disabled: !enabled || !editable || !preview.count }),
      anchor("Back to search", link("search", { filters }))));
}

function render(view, ctx) {
  const status = h("div", { role: "status" });
  const content = h("div");
  const refresh = button("Refresh coverage", () => run());
  const warning = h("div", { role: "status" });
  let batch, draft;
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
      const data = await get("/coverage", {}, ctx.signal);
      status.textContent = "";
      batch = summary(data, run, ctx.address.filters);
      if (draft) batch.querySelector("button").disabled = true;
      content.replaceChildren(...(data.loading ? [note(`Coverage is incomplete. ${data.counted} of ${data.recordings} recordings counted, ${data.failures} failed. Waiting for the viewer worker.`)] : []),
        h("div", { class: "two" }, batch, draft || choices(data, run, changed)),
        ...(data.as_of ? [h("p", { class: "quiet" }, `Oldest recording count: ${new Date(data.as_of).toISOString()}. Speech changes can take a worker pass to appear.`)] : []),
        table("Exact and fuzzy search", data.rows, data.loading), table("Meaning search", data.preview.rows, data.loading),
        ...(data.replica ? [h("section", { class: "card" }, h("h2", {}, "Separate listener index"),
          h("p", {}, `${data.replica.tokens} tokens reserved today (UTC). The viewer does not use this allowance.`),
          data.replica.as_of && h("small", { class: "quiet" }, data.replica.as_of === "pending" ? "Waiting for the viewer worker." : `Counted ${new Date(data.replica.as_of).toISOString()}.`),
          data.replica.models.map((model) => h("p", {}, `${model.name} (${model.dimensions} dimensions): ${model.texts ?? "Pending"} texts`)))] : []));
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

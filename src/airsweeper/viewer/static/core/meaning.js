// Opening a saved address, editing a filter or pressing Back can preview, but cannot send.
import { choose } from "../actions/listening.js";
import { link } from "./address.js";
import { get, send } from "./api.js";
import { h } from "./dom.js";
import { count, mhz } from "./format.js";
import { anchor, button, note } from "./parts.js";
import { question } from "./results.js";
import { detailTarget, openResult, resultRow } from "./rows.js";
import { full } from "./time.js";

const usd = new Intl.NumberFormat("en-GB", { style: "currency", currency: "USD", currencyDisplay: "narrowSymbol", maximumFractionDigits: 8 });

export function estimate({ tokens }, { daily, spent, dollars, left, price }) {
  const cost = (n) => usd.format(n * price / 1e6);
  return `${usd.format(dollars)} spent or reserved in total · ${usd.format(left)} left. Today (UTC) ${cost(spent)} of ${cost(daily)} used (${count(spent)} of ${count(daily)} tokens).`
    + (tokens ? ` Estimated cost for ${count(tokens)} ${tokens === 1 ? "token" : "tokens"} is ${cost(tokens)}.` : "");
}

/** Report missing text independently of the time the ordinary search takes. */
export async function gaps(node, { from, to }, signal) {
  try {
    const { possible, ready, loading } = await get("/coverage/gaps", { from, to }, signal);
    if (loading) {
      node.replaceChildren(note("Text coverage is still being counted. ", anchor("Check coverage", link("coverage"), { cls: "" })));
    } else if (possible && ready <= possible * 0.8) {
      node.replaceChildren(note(`${possible - ready} of ${possible} messages and calls in this period have no searchable text. `,
        anchor("Check coverage", link("coverage"), { cls: "" })));
    }
  } catch (error) {
    if (!signal.aborted) node.textContent = "Text coverage could not be checked.";
  }
}

/** Only the search form submits. Links and filters may reuse an existing vector. */
export async function askMeaning(filters, submit = false, after) {
  const { q, zone, filter } = question(filters);
  return send("POST", "/meaning/query", { q, zone, filter, send: submit, after, hybrid: String(filters.hybrid) !== "no" });
}

const addressOf = ({ key, recording }) => ({ key, rec: recording });

function result(address, item, before) {
  const when = item.count === 1 ? full(item.last) : `First ${full(item.first)} · Last ${full(item.last)}`;
  const summary = h("summary", { ...detailTarget(addressOf(item)), on: { keydown(event) {
    if (event.key !== "Enter") return;
    event.preventDefault();
    openResult(event.currentTarget);
  } } }, h("span", {}, item.passage),
    h("small", { class: "quiet" }, `Heard ${item.count === 1 ? "once" : count(item.count) + " times"} · ${when} · ${item.channels.map(mhz).join(", ")}`));
  const list = h("ol");
  const group = h("details", { class: "passage" }, summary, list);
  group.addEventListener("toggle", () => {
    if (!group.open || list.childElementCount) return;
    list.append(...item.hearings.map(({ key, recording, t, freq_hz, field, type }) =>
      h("li", {}, anchor(`${field === "Transcript" ? "Call" : "Message"} · ${full(t)} · ${mhz(freq_hz)} · ${type}`,
        link("search", { ...address, item: { key, rec: recording } }), { cls: "" }))));
  });
  return resultRow(h("li", { class: "row", "data-key": item.key }, before, group), item.hearings.map(addressOf));
}

function preview(reply) {
  if (!reply.query) return note("Type words and choose Search. Filters stay here.");
  const over = reply.spent + reply.tokens > reply.daily || reply.tokens * reply.price / 1e6 > reply.left;
  return h("div", { class: "card" }, h("h2", {}, "Search by meaning"),
    !reply.enabled ? note("Meaning search is off. Exact and Fuzzy still work.")
      : over ? note("The remaining budget will not cover this search. Try Exact or Fuzzy.")
        : h("p", {}, `Choose Search to send “${reply.query}” to the configured server. Filters stay here.`),
    h("p", { class: "quiet" }, estimate(reply, reply)));
}

/** A ranked page contains passages. Selecting one means every hearing it lists. */
export function meaning(ctx) {
  const { filters } = ctx.address;
  const controls = anchor("Coverage and settings", link("coverage", { filters }));
  const calls = new Map();
  const listen = button("Listening test", () => choose({ items: [...calls.values()] }));
  listen.hidden = true;
  const info = h("div");
  const warning = h("div");
  const header = h("div", {}, info, warning, h("div", { class: "acts" }, controls, listen));
  async function page(early, after, signal) {
    const reply = filters.q ? await (early || askMeaning(filters, false, after)) : {};
    if (signal.aborted) return;
    if (!after) {
      calls.clear();
      warning.replaceChildren();
      info.replaceChildren(reply.items ? h("p", { class: "quiet small" }, "Identical texts are grouped. Enter opens the latest hearing. Space expands the group.") : preview(reply));
      if (reply.items && !reply.items.length) gaps(warning, reply.period, signal);
    }
    if (reply.partial && !warning.childElementCount) warning.append(note("Some of the archive has no vector yet. These results cover only the indexed text. ",
      anchor("Check coverage", link("coverage", { filters }), { cls: "" })));
    for (const item of reply.items || []) {
      const call = item.hearings.find(({ field }) => field === "Transcript");
      if (call) calls.set(call.recording + call.key, addressOf(call));
    }
    listen.hidden = !calls.size;
    return { titles: {}, notes: [], also_identities: [], filter: {}, items: [], after: null, preview: !reply.items, ...reply };
  }
  return {
    page, header, more: "More", one: ["likely match", "likely matches"], title: (item) => item.passage,
    selectionId: (item) => item.passage_id,
    picked: (n) => ` (${count(n)} ${n === 1 ? "item" : "items"})`, picks: (item) => item.hearings.map(addressOf),
    row: (item, { before }) => result(ctx.address, item, before),
  };
}

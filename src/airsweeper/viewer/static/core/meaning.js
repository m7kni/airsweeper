// Opening a saved address, editing a filter or pressing Back can preview, but cannot send.
import { choose } from "../actions/listening.js";
import { link } from "./address.js";
import { get, send } from "./api.js";
import { h } from "./dom.js";
import { count } from "./format.js";
import { anchor, button, note } from "./parts.js";
import { question } from "./results.js";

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
export async function askMeaning(filters, submit = false) {
  return send("POST", "/meaning/query", { ...question(filters), send: submit });
}

export function meaning(ctx, answered, submitted) {
  const node = h("div", { "aria-live": "polite" });
  const { filters } = ctx.address;
  const controls = anchor("Coverage and settings", link("coverage", { filters }));
  async function load() {
    node.replaceChildren(h("p", {}, submitted ? "Finding likely matches…" : "Checking for a saved vector…"));
    try {
      const reply = await (submitted ?? askMeaning(filters));
      if (!reply.items) {
        const over = reply.spent + reply.tokens > reply.daily || reply.tokens * reply.price / 1e6 > reply.left;
        node.replaceChildren(h("div", { class: "card" }, h("h2", {}, "Search by meaning"),
          !reply.enabled ? note("Meaning search is off. Exact and Fuzzy still work.")
            : over ? note("The remaining budget will not cover this search. Try Exact or Fuzzy.")
              : h("p", {}, `Choose Search to send “${reply.query}” to the configured server. Filters stay here.`),
          h("p", { class: "quiet" }, estimate(reply, reply)),
          controls));
        return;
      }
      node.replaceChildren(h("p", {}, reply.more ? "Best 50 likely matches. Narrow the filters to see others." : `${reply.items.length} likely ${reply.items.length === 1 ? "match" : "matches"}`),
        ...(reply.items.length ? [button("Listening test", () => choose({
          items: reply.items.map(({ key, recording }) => ({ key, rec: recording })),
        }))] : []),
        ...reply.items.map((item) => h("article", { class: "card" },
          h("h2", {}, anchor("Likely match", link("search", { ...ctx.address, item: { key: item.key, rec: item.recording } }), { cls: "" })),
          h("small", {}, `${item.field} · ${item.date} UTC`), h("p", {}, item.passage))), controls);
      if (reply.partial) node.prepend(note("Some of the archive has no vector yet. These results cover only the indexed text. ",
        anchor("Check coverage", link("coverage", { filters }), { cls: "" })));
      if (!reply.items.length) {
        const warning = h("div");
        node.prepend(warning);
        gaps(warning, reply.period, ctx.signal);
      }
    } catch (error) {
      node.replaceChildren(note(error.message, " Try Exact or Fuzzy."), controls);
    } finally {
      answered();
    }
  }
  if (filters.q) load();
  else {
    node.append(note("Type words and choose Search. Filters stay here."), controls);
    answered();
  }
  return { node, pause() {}, resume() {} };
}

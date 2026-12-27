// Opening a saved address, editing a filter or pressing Back can preview, but cannot send.
import { link } from "./address.js";
import { get, send } from "./api.js";
import { h } from "./dom.js";
import { anchor, button, note } from "./parts.js";
import { question } from "./results.js";

export function estimate({ words }, { daily, spent }) {
  const price = (n) => `£${(n / 10000).toFixed(4)}`;
  return `${words} ${words === 1 ? "word" : "words"} · simulated cost ${price(words)} · ${spent} of ${daily} words reserved today (UTC). Daily limit ${price(daily)}. No real charge.`;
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

export function meaning(ctx, answered) {
  const node = h("div", { "aria-live": "polite" });
  const { filters } = ctx.address;
  const controls = anchor("Coverage and settings", link("coverage", { filters }));
  async function load(confirm) {
    node.replaceChildren(h("p", {}, confirm ? "Finding likely matches…" : "Checking the estimate…"));
    try {
      const reply = await send("POST", "/meaning/query", { ...question(filters), send: confirm });
      if (!confirm) {
        node.replaceChildren(h("div", { class: "card" }, h("h2", {}, "Search by meaning"),
          h("p", {}, `Your typed words will also go to the local stand-in: “${reply.query}”. Filters stay here.`),
          h("p", { class: "quiet" }, estimate(reply, reply)),
          !reply.enabled && note("Meaning search is off. Exact and Fuzzy still work."),
          reply.enabled && reply.spent + reply.words > reply.daily && note("Not enough words left today. Try Exact or Fuzzy."),
          h("div", { class: "acts" }, button("Send words and search", () => load(true), { cls: "main", disabled: !reply.enabled || reply.spent + reply.words > reply.daily }), controls)));
        return;
      }
      node.replaceChildren(h("p", {}, reply.more ? "Newest 50 likely matches. Narrow the filters to see others." : `${reply.items.length} likely ${reply.items.length === 1 ? "match" : "matches"}`),
        ...reply.items.map((item) => h("article", { class: "card" },
          h("h2", {}, anchor("Likely match", link("search", { ...ctx.address, item: { key: item.key, rec: item.recording } }), { cls: "" })),
          h("small", {}, `${item.field} · ${item.date} UTC`), h("p", {}, item.passage))), controls);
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
  if (filters.q) load(false);
  else {
    node.append(note("Type words to preview the cost before sending."), controls);
    answered();
  }
  return { node, pause() {}, resume() {} };
}

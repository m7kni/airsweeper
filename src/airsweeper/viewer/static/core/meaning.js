// Opening a saved address, editing a filter or pressing Back can preview, but cannot send.
import { choose } from "../actions/listening.js";
import { link } from "./address.js";
import { get, send } from "./api.js";
import { h } from "./dom.js";
import { count, mhz } from "./format.js";
import { anchor, button, note } from "./parts.js";
import { question } from "./results.js";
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
  return send("POST", "/meaning/query", { ...question(filters), send: submit, after });
}

function result(address, item) {
  const when = item.count === 1 ? full(item.last) : `First ${full(item.first)} · Last ${full(item.last)}`;
  const summary = h("summary", {}, h("span", {}, item.passage),
    h("small", { class: "quiet" }, `Heard ${item.count === 1 ? "once" : count(item.count) + " times"} · ${when} · ${item.channels.map(mhz).join(", ")}`));
  const list = h("ol");
  const group = h("details", { class: "passage" }, summary, list);
  group.addEventListener("toggle", () => {
    if (!group.open || list.childElementCount) return;
    list.append(...item.hearings.map(({ key, recording, t, freq_hz, field, type }) =>
      h("li", {}, anchor(`${field === "Transcript" ? "Call" : "Message"} · ${full(t)} · ${mhz(freq_hz)} · ${type}`,
        link("search", { ...address, item: { key, rec: recording } }), { cls: "" }))));
  });
  return group;
}

export function meaning(ctx, answered, submitted) {
  const node = h("div");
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
      const list = h("div");
      const total = h("span", { role: "status" });
      const warning = h("div");
      const calls = new Map();
      const listen = button("Listening test", () => choose({ items: [...calls.values()] }));
      const problem = h("div", { role: "alert" });
      let after;
      const more = button("More", async () => {
        more.disabled = true;
        problem.replaceChildren();
        try {
          const next = await askMeaning(filters, false, after);
          const start = list.childElementCount;
          append(next);
          list.children[start]?.querySelector("summary").focus();
        } catch (error) {
          problem.append(note(error.message));
        } finally {
          more.disabled = false;
        }
      });
      function append(page) {
        if (page.partial && !warning.childElementCount) warning.append(note("Some of the archive has no vector yet. These results cover only the indexed text. ",
          anchor("Check coverage", link("coverage", { filters }), { cls: "" })));
        for (const item of page.items) {
          const call = item.hearings.find(({ field }) => field === "Transcript");
          if (call) calls.set(call.recording + call.key, { key: call.key, rec: call.recording });
          list.append(result(ctx.address, item));
        }
        listen.hidden = !calls.size;
        after = page.after;
        more.hidden = !after;
        const n = list.childElementCount;
        total.textContent = `${count(n)} likely ${n === 1 ? "match" : "matches"} · Identical texts are grouped.`;
      }
      node.replaceChildren(warning, h("div", { class: "acts" }, total, listen), list, problem,
        h("div", { class: "acts" }, more, controls));
      append(reply);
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

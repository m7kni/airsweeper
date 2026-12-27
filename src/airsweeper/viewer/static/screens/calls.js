// Calls: the shared result list with only calls in it, and the filters that calls have. A result opens
// beside the list with its whole conversation, which panel/conversation.js draws and plays.
import { change, link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { redraw } from "../core/focus.js";
import { conversations } from "../core/conversations.js";
import { button, choice, field } from "../core/parts.js";
import { firstPage, resultList } from "../core/results.js";
import { ticks, times } from "./search.js";

const CALLS = { kind: "call" };
const STATUS = [["", "Any"], ["audio", "Decoded"], ["encrypted-skip", "Encrypted, not decoded"], ["failed", "Decoding failed"]];
const COLOURS = Array.from({ length: 16 }, (_, code) => [String(code), String(code)]);

const views = new WeakMap(); // the list of each view, for leave() and resume()
let handed; // the first page that was asked for before the address changed: {href, reply}

const one = (filters, name) => filters[name]?.[0] ?? "";

/** A list to choose one value from. A value of the address that is not in it is shown too. */
function pick(label, name, options, filters, open) {
  const value = one(filters, name);
  const every = options.some(([v]) => v === value) ? options : [...options, [value, value]];
  return field(label, { name, id: `c-${name}`, value, options: every, on: { change: ({ target }) => open((now) => ({ ...now, [name]: target.value })) } });
}

function form(submit, ...parts) {
  const problem = h("p", { class: "problem", role: "alert", hidden: true });
  const say = (text) => {
    problem.textContent = text;
    problem.hidden = !text;
  };
  const send = (event) => {
    event.preventDefault();
    say("");
    submit(new FormData(event.target), say);
  };
  return h("form", { on: { submit: send } }, parts, problem);
}

function lengths(filters, open) {
  const [, low = "", high = ""] = /^([\d.]*)\.\.([\d.]*)$/.exec(one(filters, "length")) || [];
  const edge = (name, label, value) =>
    h("input", { name, id: `c-${name}`, inputmode: "decimal", placeholder: label, "aria-label": `Length ${label.toLowerCase()}, in seconds`, autocomplete: "off", value });
  return form((data, say) => {
    const [from, to] = ["shortest", "longest"].map((name) => data.get(name).trim().replace(",", "."));
    if ([from, to].some((text) => text && !/^\d+(\.\d+)?$/.test(text))) return say("Write the length as a number of seconds.");
    if (from && to && Number(from) >= Number(to)) return say("The first length must be the shorter one.");
    return open((now) => ({ ...now, length: from || to ? `${from}..${to}` : "" }));
  }, h("fieldset", {}, h("legend", {}, "Length (seconds)"),
    h("div", { class: "pair" }, edge("shortest", "From", low), edge("longest", "Below", high), h("button", { class: "btn small", id: "c-length" }, "Set"))));
}

/** A talkgroup or a radio, by its number or its name. One number on two systems is two, so it asks. */
function person(label, name, open, signal) {
  const suggestions = h("datalist", { id: `c-${name}-list` });
  const found = h("div", { class: "found" });
  const system = (id) => decodeURIComponent(id.split(":")[0]);
  const words = (who) => (who.name ? `${who.name} (${who.value})` : who.value);
  const use = (who) => open((now) => ({ ...now, id: [...(now.id || []).filter((id) => system(id) !== who.scheme), who.id] }));
  const node = form(async (data, say) => {
    const text = data.get(name).trim();
    found.replaceChildren();
    if (!text) return;
    try {
      const reply = await get("/calls/choices", { [name]: text }, signal);
      const all = reply[`${name}s`];
      if (all.length === 1) use(all[0]);
      else if (all.length) found.replaceChildren(...all.map((who) => button(`${words(who)} on ${who.scheme}`, () => use(who), { cls: "link" })));
      else say(`No call has a ${name} called ${text}.${reply.loading ? " Some recordings are still being read." : ""}`);
    } catch (error) {
      if (!signal.aborted) say(error.retry === undefined ? "This did not work. Try again." : error.message);
    }
  }, h("fieldset", {}, h("legend", {}, label),
    h("div", { class: "pair" },
      h("input", { name, id: `c-${name}`, list: suggestions.id, "aria-label": `${label}, number or name`, autocomplete: "off" }),
      h("button", { class: "btn small", id: `c-${name}-set`, "aria-label": `Set the ${name}` }, "Set")), suggestions, found));
  const suggest = (list) => suggestions.replaceChildren(...list.map((who) => h("option", { value: who.value }, words(who))));
  return { node, suggest };
}

function render(view, ctx) {
  const { filters } = ctx.address;
  const typed = (filters.q || []).join(" ").trim();
  const each = ctx.address.tab === "calls"; // one row for each call. Without it, one card for each conversation
  const of = each ? undefined : conversations(Object.keys(filters).some((name) => name !== "mode"));
  let next = filters; // what is asked for now, so that a second quick change adds to it
  let asking;

  const problem = h("p", { class: "problem", id: "q-problem", role: "alert", hidden: true });
  const box = h("input", { id: "q", name: "q", type: "search", value: typed, autocomplete: "off", spellcheck: "false", "aria-describedby": "q-problem", placeholder: "Words that were said, names, IDs" });
  const wrong = (error) => {
    problem.textContent = error.message;
    problem.hidden = false;
    box.setAttribute("aria-invalid", "true");
  };

  /** Ask first and change the address then, so that a mistake keeps the results that are here. */
  async function open(update) {
    asking?.abort();
    asking = new AbortController();
    const { signal } = asking;
    const wanted = update(next);
    const q = String(wanted.q ?? "") === String(next.q ?? "") ? box.value.trim() : String(wanted.q ?? "");
    next = { ...wanted, q: q ? [q] : [] };
    const href = link("calls", { ...change(ctx.address, { item: undefined }), filters: next });
    problem.hidden = true;
    box.removeAttribute("aria-invalid");
    const reply = (async () => firstPage({ ...next, ...CALLS }, AbortSignal.any([signal, ctx.signal]), of))();
    try {
      await reply;
    } catch (error) {
      if (signal.aborted || ctx.signal.aborted) return;
      if (error.status === 400 && !error.suggest) {
        next = filters;
        wrong(error);
        return;
      }
    }
    if (signal.aborted || ctx.signal.aborted) return;
    handed = { href, reply };
    ctx.go(href, { replace: q === typed && href !== location.hash });
  }

  const mine = handed?.href === location.hash ? handed.reply : undefined;
  handed = undefined;
  mine?.catch(() => {}); // the list tells about it
  const types = h("div");
  const drawTypes = (list) => redraw(() => types.replaceChildren(ticks("Type", "type", list.map(({ type, title }) => [type, title]), filters, open)));
  const talkgroup = person("Talkgroup", "talkgroup", open, ctx.signal);
  const radio = person("Radio", "radio", open, ctx.signal);
  const list = resultList(ctx, {
    fixed: CALLS, first: mine, open, refused: wrong, of,
    async answered(_, signal) { // the choices come after the rows
      try {
        const reply = await get("/calls/choices", {}, signal);
        drawTypes(reply.types);
        talkgroup.suggest(reply.talkgroups);
        radio.suggest(reply.radios);
      } catch (error) {
        if (error.retry === undefined && !signal.aborted) console.error(error);
      }
    },
  });
  if (filters.type) drawTypes([]); // what is chosen shows before the choices are here
  const submit = (event) => {
    event.preventDefault();
    open((now) => now);
  };
  const secret = { true: "yes", false: "no" }[one(filters, "encrypted")];
  view.append(...ctx.head("Calls close together on one channel are one conversation. Open a call to see all of it."),
    h("form", { class: "sbox", role: "search", on: { submit } }, h("label", { class: "sr", for: "q" }, "Search the calls"), box, h("button", { class: "btn main" }, "Search")),
    problem,
    h("div", { class: "sbar" },
      choice("What to list", [["", "Conversations"], ["calls", "Calls"]], each ? "calls" : "", (tab) => ctx.go(link("calls", change(ctx.address, { tab: tab || undefined, item: undefined })))),
      h("span", { class: "quiet small" }, each ? "Every call on its own." : "One card for each conversation with a call that fits.")),
    h("div", { class: "split" },
      h("div", { class: "filters", role: "group", "aria-label": "Filters" },
        times(filters, open),
        talkgroup.node,
        radio.node,
        pick("Status", "field.status", STATUS, filters, open),
        pick("Encrypted", "encrypted", [["", "Any"], ["yes", "Only encrypted"], ["no", "Not encrypted"]], secret ? { encrypted: [secret] } : filters, open),
        ticks("Sound", "has", [["audio", "Has sound"]], filters, open),
        lengths(filters, open),
        pick("Slot", "field.slot", [["", "Any"], ["1", "1"], ["2", "2"]], filters, open),
        pick("Colour code", "field.colour", [["", "Any"], ...COLOURS], filters, open),
        types),
      h("section", { "aria-label": "Results" }, list.node)));

  views.set(view, {
    leave() {
      asking?.abort();
      list.pause();
    },
    resume() {
      box.value = typed;
      next = filters;
      list.resume();
    },
  });
}

export default {
  title: "Calls and conversations",
  styles: true,
  render,
  leave: (view) => views.get(view)?.leave(),
  resume: (view) => views.get(view)?.resume(),
};

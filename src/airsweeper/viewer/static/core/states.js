// What a screen says when it has no rows to show, and the part of a screen that loads.
import { change, link } from "./address.js";
import { h } from "./dom.js";
import { redraw } from "./focus.js";
import { icon } from "./icons.js";
import { anchor, button } from "./parts.js";

const STATES = {
  __proto__: null, // the kind may come from the server
  empty: ["search", "Nothing matched", "Try fewer words, or remove a filter."],
  "no-capture": ["gap", "Nothing was recorded then", "No radio was recording this time and band, so there is nothing to search."],
  indexing: ["clock", "Still being indexed", "Recordings from this period are still being read. More items will appear."],
  error: ["warn", "The data did not load", "Something went wrong in the viewer."],
  off: ["live", "The radio computer is off", "Live listening and new recordings need it. Everything already saved still works."],
};

/** kind: loading, empty, no-capture, indexing, error or off. title, text and actions replace the usual ones. */
export function message(kind, { title, text, actions = [] } = {}) {
  if (kind === "loading") {
    return h("div", { class: "skel", role: "status" }, h("span", { class: "sr" }, title || "Loading"),
      Array.from({ length: 8 }, () => h("i")));
  }
  const [picture, usual, more] = STATES[kind];
  return h("div", { class: `state ${kind}`, role: kind === "error" ? "alert" : "status" },
    icon(picture), h("h2", {}, title || usual), h("p", {}, text || more),
    actions.length > 0 && h("div", { class: "acts center" }, actions));
}

/** The filters in use, each with a button that takes it off. label(name, value) gives the words. */
function chosen(address, label, go, removeTogether) {
  const all = Object.entries(address.filters).flatMap(([name, values]) => values.map((value) => [name, value]));
  if (!all.length) return null;
  const without = (filters) => () => go(link(address.screen, { ...change(address, { item: undefined }), filters }));
  return h("div", { class: "active", role: "group", "aria-label": "Filters in use" },
    all.map(([name, value]) => {
      const rest = { ...address.filters, [name]: address.filters[name].filter((v) => v !== value) };
      const paired = removeTogether.find((keys) => keys.includes(name));
      for (const key of paired || []) delete rest[key];
      const aria = `Remove the filter ${label(name, value)}`;
      return button(label(name, value), without(rest), { cls: "small pill", icon: "x", aria });
    }),
    button("Clear all", without({}), { cls: "link" }));
}

/**
 * The part of a screen that loads. The filters in use stay above it in every state.
 *
 * load(signal) returns the data, or {state: "empty", title, text} for one of the states above.
 * show(data) returns what to draw. reload() stops the request before it, so its rows never appear.
 * Each group of keys in removeTogether is cleared when one of its chips is removed.
 */
export function region(ctx, { label = (name, value) => `${name}: ${value}`, load, show, removeTogether = [] }) {
  const body = h("div");
  let run;
  let filled = false;
  let last;
  const draw = (...nodes) => redraw(() => body.replaceChildren(...nodes.flat(Infinity).filter(Boolean)));

  async function answer(signal) {
    try {
      const data = await load(signal);
      if (signal.aborted) return null;
      if (!data?.state) {
        last = data;
        return { ok: true, node: show(data) };
      }
      last = undefined;
      const { state, ...words } = data;
      const off = [button("Check again", reload, { cls: "main" }), anchor("Search saved items", link("search"))];
      return { node: message(state, { actions: state === "off" ? off : [], ...words }) };
    } catch (error) {
      if (signal.aborted) return null;
      last = undefined;
      const known = error.retry !== undefined; // an ApiError, whose sentence is meant for the reader
      if (!known) console.error(error);
      const actions = error.retry ? [button("Try again", reload, { cls: "main" })] : [];
      return { node: message("error", { text: known ? error.message : undefined, actions }) };
    }
  }

  async function reload() {
    run?.abort();
    run = new AbortController();
    body.setAttribute("aria-busy", "true");
    if (!filled) draw(message("loading"));
    const found = await answer(AbortSignal.any([run.signal, ctx.signal]));
    if (!found) return;
    filled = Boolean(found.ok);
    body.removeAttribute("aria-busy");
    draw(found.node);
  }

  return {
    node: h("div", {}, chosen(ctx.address, label, ctx.go, removeTogether), body),
    reload,
    redraw() { if (last) draw(show(last)); },
  };
}

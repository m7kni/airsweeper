// Send only stored, clear calls to the shared player, keeping each recording with its key.
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { button } from "../core/parts.js";

export const called = ({ name, value }) => (name ? `${name} (${value})` : value);
export const playable = (x) => x.kind === "call" && !x.encrypted && x.audio === "stored";

/** Start a queue of playable rows in the supplied order. */
export function play(rows) {
  const calls = rows.map(({ key, recording: rec, t, seconds, from }) => ({ key, rec, t, seconds, who: from.map(called).join(", ") }));
  document.dispatchEvent(new CustomEvent("viewer:play", { cancelable: true, detail: { calls } }));
}

/** Start the latest page of calls in this card's frozen selection, oldest first. */
export function groupPlayer(person, ctx, scope) {
  const status = h("span", { role: "status", class: "small" });
  const start = button("Play talkgroup", async () => {
    if (start.hasAttribute("aria-busy")) return;
    start.setAttribute("aria-busy", "true");
    status.textContent = "Finding calls…";
    try {
      const page = await get("/trunked/items", { ...scope, group: person.id, talkgroup: undefined, kind: "call", view: "timeline", limit: 100 }, ctx.signal);
      if (!start.isConnected || ctx.signal.aborted) return;
      const calls = page.items.filter(playable).reverse();
      status.textContent = (calls.length ? `Playing ${calls.length} ${calls.length === 1 ? "call" : "calls"}.` : "No stored audio here.") +
        (page.after ? " Only the latest page was checked. Open the timeline for older calls." : "");
      if (calls.length) play(calls);
    } catch (error) {
      if (!ctx.signal.aborted) status.textContent = error.message;
    } finally {
      start.removeAttribute("aria-busy");
    }
  }, { cls: "small", aria: `Play talkgroup ${called(person)}` });
  return [start, status];
}

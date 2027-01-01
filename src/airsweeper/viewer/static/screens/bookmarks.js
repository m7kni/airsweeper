import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { mhz } from "../core/format.js";
import { anchor, button } from "../core/parts.js";
import { full } from "../core/time.js";

export default {
  title: "Bookmarks",
  render(view, ctx) {
    const list = h("ul", { class: "plain", "aria-label": "Saved bookmarks" });
    const status = h("p", { role: "status" });
    const more = button("More bookmarks", () => load());
    more.hidden = true;
    let after;
    async function load() {
      const focused = document.activeElement === more;
      more.disabled = true;
      status.textContent = "Loading bookmarks…";
      try {
        const result = await get("/bookmarks", { after }, ctx.signal);
        if (ctx.signal.aborted) return;
        after = result.after;
        for (const one of result.bookmarks) {
          const pair = one.frequencies_hz.length === 2;
          const label = pair ? "Comparison" : "Measurement";
          list.append(h("li", {}, anchor(one.note || label, link(pair ? "compare" : "measure", {
            filters: { bookmark: one.id },
          }), { cls: "" }), h("p", { class: "quiet small" }, `${label} · ${one.frequencies_hz.map(mhz).join(" and ")} · ${full(Date.parse(one.at))}`)));
        }
        more.disabled = false;
        more.firstElementChild.textContent = "More bookmarks";
        more.hidden = !after;
        if (focused && document.activeElement === document.body) {
          (after ? more : list.lastElementChild?.querySelector("a"))?.focus();
        }
        status.textContent = list.childElementCount ? "" : "No saved bookmarks yet.";
      } catch (error) {
        if (!ctx.signal.aborted) {
          status.textContent = error.message;
          more.firstElementChild.textContent = "Retry";
          more.hidden = false;
        }
      } finally {
        more.disabled = false;
      }
    }
    view.replaceChildren(...ctx.head("Open a saved measurement or comparison. Opening it still checks that its samples can be read."), list, status, more);
    void load();
  },
};

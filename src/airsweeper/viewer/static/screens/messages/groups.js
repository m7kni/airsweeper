// Group the shown rows, not the search. The list still owns its cursors, count and selection.
import { h } from "../../core/dom.js";
import { redraw } from "../../core/focus.js";
import { anchor, check } from "../../core/parts.js";

let chosen = false;

export function recipientGroups(recipientLink) {
  const groups = new WeakMap();
  const note = h("span", { class: "quiet small", hidden: !chosen }, "Only shown rows are grouped.");
  const toggle = check("Group by recipient", { checked: chosen, id: "message-group" });
  const input = toggle.querySelector("input");
  const control = h("div", {}, toggle, note);

  function cell(people) {
    const element = h("span", { class: "message-recipients" }, people.length ? people.map(({ id, label }, index) => [
      index > 0 && ", ", anchor(label, recipientLink(id), { cls: "", aria: `Filter by recipient ${label}` }),
    ]) : "Not known");
    groups.set(element, {
      key: JSON.stringify(people.map(({ id }) => id).sort()),
      label: people.length ? `Recipient: ${people.map(({ label }) => label).join(", ")}` : "Recipient not known",
    });
    return element;
  }

  function attach(body, signal) {
    const observe = () => changes.observe(body, { childList: true });
    let order = [];
    function arrange() {
      const rows = [...body.querySelectorAll(":scope > tr[data-key]")];
      const live = new Set(rows);
      // Restore server order after a toggle, and append later pages in server order.
      order = order.filter((row) => live.has(row));
      const before = new Set(order);
      order.push(...rows.filter((row) => !before.has(row)));
      const buckets = new Map();
      if (input.checked) for (const row of order) {
        const { key, label } = groups.get(row.querySelector(".message-recipients"));
        if (!buckets.has(key)) buckets.set(key, [h("tr", {}, h("th", {
          scope: "row", colspan: row.cells.length,
        }, label))]);
        buckets.get(key).push(row);
      }
      const next = input.checked ? [...buckets.values()].flat() : order;
      if (next.length === body.rows.length && next.every((row, i) => row === body.rows[i])) return;
      changes.disconnect();
      redraw(() => body.replaceChildren(...next));
      observe();
    }
    const changes = new MutationObserver(arrange);
    observe();
    input.addEventListener("change", () => {
      chosen = input.checked;
      note.hidden = !chosen;
      arrange();
    }, { signal });
    signal.addEventListener("abort", () => changes.disconnect(), { once: true });
  }
  return { control, cell, attach };
}

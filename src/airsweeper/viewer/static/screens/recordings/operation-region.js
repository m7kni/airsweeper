// Keep an Operations action and its focus stable while its row is refreshed.
import { confirm } from "../../core/dialog.js";
import { $, $$ } from "../../core/dom.js";
import { button } from "../../core/parts.js";
import { region } from "../../core/states.js";
import { toast } from "../../core/toast.js";

export function operationRegion(ctx, refreshLabel, load, show) {
  // Pending is per radio, tuner card or job, not per rendered button. A manual
  // refresh can replace the controls while their POST is still in flight.
  const pending = new Set();
  let beforeDraw;
  const part = region(ctx, {
    async load(signal) {
      try { return await load(signal); }
      finally { if (!signal.aborted) beforeDraw?.(); }
    },
    show: (data) => show(data, control),
  });
  const refresh = button(refreshLabel, reload);

  function actions(root) { return $$("button[data-operation]", root); }

  async function reload() {
    let place;
    // Read focus just before the redraw, not when the request starts. The
    // operator may have tabbed elsewhere while the POST or GET was pending.
    const capture = () => {
      const focused = document.activeElement;
      if (!focused?.matches("button[data-operation]") || !part.node.contains(focused)) return;
      const row = focused.closest("[data-key]");
      const buttons = actions(row);
      const index = buttons.indexOf(focused);
      const nearby = [...buttons.slice(index + 1), ...buttons.slice(0, index).reverse()];
      place = { focused, key: row.dataset.key, nearby: nearby.map((node) => node.dataset.name) };
    };
    beforeDraw = capture;
    await part.reload();
    if (beforeDraw === capture) beforeDraw = null;
    if (!place || ctx.signal.aborted || place.focused.isConnected) return;
    // The core redraw restores surviving controls by name and row key. Only
    // choose a neighbour when that control disappeared or is now disabled.
    if (![document.body, $("#view h1")].includes(document.activeElement)) return;
    const row = $$("[data-key]", part.node).find((node) => node.dataset.key === place.key);
    const choices = row ? actions(row).filter((node) => !node.disabled) : [];
    const neighbour = place.nearby.map((name) => choices.find((node) => node.dataset.name === name)).find(Boolean);
    (neighbour || choices[0] || refresh).focus({ preventScroll: true });
  }

  function setPending(key, busy) {
    if (busy) pending.add(key);
    else pending.delete(key);
    for (const node of actions(part.node)) {
      if (node.dataset.operation !== key || node.disabled) continue;
      if (busy) node.setAttribute("aria-disabled", "true");
      else node.removeAttribute("aria-disabled");
    }
  }

  function control(key, label, submit, { ask, ...options } = {}) {
    const blocked = () => action.disabled || pending.has(key);
    const run = async () => {
      if (blocked()) return;
      setPending(key, true);
      try {
        try { await submit(); }
        catch (error) { toast(error.message); }
        if (!ctx.signal.aborted) await reload();
      } finally { setPending(key, false); }
    };
    const action = button(label, () => {
      if (blocked()) return;
      if (ask) confirm({ ...ask, onConfirm: run });
      else run();
    }, options);
    action.dataset.operation = key;
    if (pending.has(key) && !action.disabled) action.setAttribute("aria-disabled", "true");
    return action;
  }

  return { node: part.node, refresh, reload };
}

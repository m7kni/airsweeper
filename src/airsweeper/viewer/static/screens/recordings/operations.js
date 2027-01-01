// Operator controls live beside the recording and processing tabs.
import { get, send } from "../../core/api.js";
import { $, $$, h } from "../../core/dom.js";
import { extraDecoders } from "../../core/extra-decoders.js";
import { button, facts } from "../../core/parts.js";
import { region } from "../../core/states.js";
import { toast } from "../../core/toast.js";
import { groupingDiagnostics } from "./grouping-diagnostics.js";

const path = "/operations/radios";
const mhz = (hz) => `${hz / 1e6} MHz`;

const modes = {
  shared: "Share sweep across both tuners",
  fixed: "Sweep on tuner 1, hold tuner 2 fixed",
  first: "Sweep on tuner 1 only",
  second: "Sweep on tuner 2 only",
};

// Pending is per radio, tuner card or job, not per rendered button. A manual
// refresh can replace the controls while their POST is still in flight.
function operationRegion(view, ctx, title, refreshLabel, load, show) {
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

  function control(key, label, submit, options) {
    const action = button(label, async () => {
      if (action.disabled || pending.has(key)) return;
      setPending(key, true);
      try {
        try { await submit(); }
        catch (error) { toast(error.message); }
        if (!ctx.signal.aborted) await reload();
      } finally { setPending(key, false); }
    }, options);
    action.dataset.operation = key;
    if (pending.has(key) && !action.disabled) action.setAttribute("aria-disabled", "true");
    return action;
  }

  view.append(h("div", { class: "acts" }, h("h2", {}, title), refresh), part.node);
  reload();
}

function duoCard(duo, writable, control) {
  if (duo === undefined) return null;
  if (!duo) return h("p", {}, "RSPduo recorder unavailable.");
  const controls = h("div", { class: "acts" });
  for (const [mode, label] of Object.entries(modes)) {
    if (mode === duo.requested || (mode === "fixed" && !duo.fixed)) continue;
    controls.append(control("duo", label,
      () => send("POST", "/operations/duo", { revision: duo.revision, mode }), { name: mode }));
  }
  return h("section", { class: "card", "data-key": "duo" }, h("h3", {}, "RSPduo · Tuners 1 and 2"),
    h("p", {}, `Visit setting: ${modes[duo.started]}.`),
    duo.requested !== duo.started && h("p", {}, `Next visit: ${modes[duo.requested]}.`),
    h("p", { class: "quiet" }, "Above 2 MS/s or a 1.536 MHz filter, choose one tuner. Rates and gains come from the recorder settings."),
    !duo.fixed && h("p", { class: "quiet" }, "To hold tuner 2 fixed, start record-duo with --fixed-hz."),
    duo.last ? h("p", {}, "Final visit. No more changes.") : writable && controls);
}

export function operations(view, ctx) {
  operationRegion(view, ctx, "Radio fleet", "Refresh radios", (signal) => get(path, {}, signal),
    ({ radios, writable, duo }, control) => [duoCard(duo, writable, control), radios.length ? radios.map((radio) => {
      const { slot, generation, revision, current, health, centre_hz: centre } = radio;
      const pinned = radio.mode === "pinned";
      const key = `radio-${slot}`;
      const action = control(key, pinned ? "Resume sweep" : "Pin channel",
        () => send("POST", path, { slot, generation, revision, mode: pinned ? "roving" : "pinned" }),
        { name: "radio-mode", disabled: health !== "online" });
      return h("section", { class: "card", "data-key": key }, h("h3", {}, `Radio ${slot} · ${health}`),
        h("p", {}, pinned ? "Pinned monitoring" : "Roving sweep", current ? "" : " (awaiting confirmation)",
          centre !== null && ` · Last tuned to ${mhz(centre)}`),
        h("p", { class: "quiet" }, `${mhz(radio.low_hz)} to ${mhz(radio.high_hz)} · ${radio.rates.join(", ")} samples/s`),
        writable && action);
    }) : h("p", {}, "No radio agents registered.")]);
  queues(view, ctx);
  view.append(groupingDiagnostics(ctx), h("section", { class: "card", "aria-label": "Extra decoders" }, extraDecoders(ctx.signal)));
}

const labels = { viewer: "Viewer", harvest: "Harvest", harvest_control: "Harvest controls", transcription: "Transcription", embeddings: "Embeddings" };
const verbs = { pause: "Pause", resume: "Resume", retry: "Retry" };
const kinds = { export: "export", edit: "edit", turn: "undo or redo", clip_decode: "clip reading", other: "job" };

function queues(view, ctx) {
  operationRegion(view, ctx, "Queues", "Refresh queues", (signal) => get("/operations/queues", {}, signal),
    ({ queues: totals, jobs }, control) => h("section", { class: "card" },
      facts(Object.entries(labels).map(([key, label]) => {
        const states = totals[key];
        const summary = states && Object.entries(states).map(([state, n]) => `${n} ${state}`).join(", ");
        return [label, states ? summary || "Empty" : "Not installed"];
      })),
      h("p", { class: "quiet" }, "Embeddings count sends, not waiting texts. A reservation may still be in progress."),
      jobs.length > 0 && [h("h3", {}, "Viewer jobs"),
        h("p", {}, "Pause between steps. Only failed clip readings can be retried here."),
        h("div", { class: "acts", "data-key": "viewer-jobs" }, jobs.map(({ id, kind, action, version }) =>
          control(id, `${verbs[action]} ${kinds[kind]} ${id.slice(0, 8)}`,
            () => send("POST", `/operations/jobs/${id}`, { action, version }), { name: `job-${id}` }))),
        jobs.length === 100 && h("p", {}, "Showing the first 100 jobs, paused jobs first.")]));
}

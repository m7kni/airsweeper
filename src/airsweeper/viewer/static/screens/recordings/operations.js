// Operator controls live beside the recording and processing tabs.
import { get, send } from "../../core/api.js";
import { h } from "../../core/dom.js";
import { extraDecoders } from "../../core/extra-decoders.js";
import { button, facts } from "../../core/parts.js";
import { region } from "../../core/states.js";
import { toast } from "../../core/toast.js";

const path = "/operations/radios";
const mhz = (hz) => `${hz / 1e6} MHz`;

const modes = {
  shared: "Share sweep across both tuners",
  fixed: "Sweep on tuner 1, hold tuner 2 fixed",
  first: "Sweep on tuner 1 only",
  second: "Sweep on tuner 2 only",
};

function duoCard(duo, writable, reload) {
  if (duo === undefined) return null;
  if (!duo) return h("p", {}, "RSPduo recorder unavailable.");
  const controls = h("div", { class: "acts" });
  for (const [mode, label] of Object.entries(modes)) {
    if (mode === duo.requested || (mode === "fixed" && !duo.fixed)) continue;
    controls.append(button(label, async () => {
      for (const action of controls.children) action.disabled = true;
      try { await send("POST", "/operations/duo", { revision: duo.revision, mode }); }
      catch (error) { toast(error.message); }
      reload();
    }));
  }
  return h("section", { class: "card" }, h("h3", {}, "RSPduo · Tuners 1 and 2"),
    h("p", {}, `Visit setting: ${modes[duo.started]}.`),
    duo.requested !== duo.started && h("p", {}, `Next visit: ${modes[duo.requested]}.`),
    h("p", { class: "quiet" }, "Above 2 MS/s or a 1.536 MHz filter, choose one tuner. Rates and gains come from the recorder settings."),
    !duo.fixed && h("p", { class: "quiet" }, "To hold tuner 2 fixed, start record-duo with --fixed-hz."),
    duo.last ? h("p", {}, "Final visit. No more changes.") : writable && controls);
}

export function operations(view, ctx) {
  const fleet = region(ctx, {
    load: (signal) => get(path, {}, signal),
    show: ({ radios, writable, duo }) => [duoCard(duo, writable, () => {
      if (!ctx.signal.aborted) fleet.reload();
    }), radios.length ? radios.map((radio) => {
      const { slot, generation, revision, current, health, centre_hz: centre } = radio;
      const pinned = radio.mode === "pinned";
      const action = button(pinned ? "Resume sweep" : "Pin channel", async () => {
        action.disabled = true;
        try {
          await send("POST", path, { slot, generation, revision, mode: pinned ? "roving" : "pinned" });
        } catch (error) { toast(error.message); }
        if (!ctx.signal.aborted) fleet.reload();
      }, { disabled: health !== "online" });
      return h("section", { class: "card" }, h("h3", {}, `Radio ${slot} · ${health}`),
        h("p", {}, pinned ? "Pinned monitoring" : "Roving sweep", current ? "" : " (awaiting confirmation)",
          centre !== null && ` · Last tuned to ${mhz(centre)}`),
        h("p", { class: "quiet" }, `${mhz(radio.low_hz)} to ${mhz(radio.high_hz)} · ${radio.rates.join(", ")} samples/s`),
        writable && action);
    }) : h("p", {}, "No radio agents registered.")],
  });
  view.append(h("div", { class: "acts" }, h("h2", {}, "Radio fleet"), button("Refresh radios", fleet.reload)), fleet.node);
  fleet.reload();
  queues(view, ctx);
  view.append(h("section", { class: "card", "aria-label": "Extra decoders" }, extraDecoders(ctx.signal)));
}

const labels = { viewer: "Viewer", harvest: "Harvest", harvest_control: "Harvest controls", transcription: "Transcription", embeddings: "Embeddings" };
const verbs = { pause: "Pause", resume: "Resume", retry: "Retry" };
const kinds = { export: "export", edit: "edit", turn: "undo or redo", clip_decode: "clip reading", other: "job" };

function queues(view, ctx) {
  const part = region(ctx, {
    load: (signal) => get("/operations/queues", {}, signal),
    show: ({ queues: totals, jobs }) => h("section", { class: "card" },
      facts(Object.entries(labels).map(([key, label]) => {
        const states = totals[key];
        const summary = states && Object.entries(states).map(([state, n]) => `${n} ${state}`).join(", ");
        return [label, states ? summary || "Empty" : "Not installed"];
      })),
      h("p", { class: "quiet" }, "Embeddings count sends, not waiting texts. A reservation may still be in progress."),
      jobs.length > 0 && [h("h3", {}, "Viewer jobs"),
        h("p", {}, "Pause between steps. Only failed clip readings can be retried here."),
        h("div", { class: "acts" }, jobs.map(({ id, kind, action, version }) => {
          const change = button(`${verbs[action]} ${kinds[kind]} ${id.slice(0, 8)}`, async () => {
            change.disabled = true;
            try { await send("POST", `/operations/jobs/${id}`, { action, version }); }
            catch (error) { toast(error.message); }
            if (!ctx.signal.aborted) part.reload();
          });
          return change;
        })), jobs.length === 100 && h("p", {}, "Showing the first 100 jobs, paused jobs first.")]),
  });
  view.append(h("div", { class: "acts" }, h("h2", {}, "Queues"), button("Refresh queues", part.reload)), part.node);
  part.reload();
}

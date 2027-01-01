// Operator controls live beside the recording and processing tabs.
import { link } from "../../core/address.js";
import { get, send } from "../../core/api.js";
import { h } from "../../core/dom.js";
import { extraDecoders } from "../../core/extra-decoders.js";
import { anchor, facts } from "../../core/parts.js";
import { loadJobs, showJobs } from "../jobs.js";
import { loadSpeech, speechProgress } from "../shared/speech.js";
import { operationRegion } from "./operation-region.js";

const path = "/operations/radios";
const mhz = (hz) => `${hz / 1e6} MHz`;

const modes = {
  shared: "Share sweep across both tuners",
  fixed: "Sweep on tuner 1, hold tuner 2 fixed",
  first: "Sweep on tuner 1 only",
  second: "Sweep on tuner 2 only",
};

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
  const fleet = operationRegion(ctx, "Refresh radios", (signal) => get(path, {}, signal),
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
  view.append(h("div", { class: "acts" }, h("h2", {}, "Radio fleet"), fleet.refresh), fleet.node);
  fleet.reload();
  queues(view, ctx);
  const speech = operationRegion(ctx, "Refresh speech work", async (signal) => ({ report: await loadSpeech(signal) }),
    ({ report }) => speechProgress(report));
  view.append(speech.refresh, speech.node);
  speech.reload();
  view.append(h("section", { class: "card", "aria-label": "Extra decoders" }, extraDecoders(ctx.signal)));
}

const labels = { viewer: "Viewer", harvest: "Harvest", harvest_control: "Harvest controls", transcription: "Transcription", embeddings: "Embeddings" };

function queues(view, ctx) {
  const part = operationRegion(ctx, "Refresh queues", async (signal) => {
    const [queue, report] = await Promise.all([
      get("/operations/queues", {}, signal),
      loadJobs(signal).catch((error) => ({ error: error.message })),
    ]);
    return { queue, report };
  }, ({ queue: { queues: totals, jobs }, report }, control) => [
    h("section", { class: "card" }, facts(Object.entries(labels).map(([key, label]) => {
      const states = totals[key];
      const summary = states && Object.entries(states).map(([state, n]) => `${n} ${state}`).join(", ");
      return [label, states ? summary || "Empty" : "Not installed"];
    })), h("p", { class: "quiet" }, "Embeddings count sends, not waiting texts. A reservation may still be in progress.")),
    h("section", { class: "card" }, h("h3", {}, "Background jobs"), showJobs(report, control, ctx.signal, jobs),
      anchor("Open Jobs Centre", link("jobs"))),
  ]);
  view.append(h("div", { class: "acts" }, h("h2", {}, "Queues"), part.refresh), part.node);
  part.reload();
}

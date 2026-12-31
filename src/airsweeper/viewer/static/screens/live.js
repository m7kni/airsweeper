import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { $, h } from "../core/dom.js";
import { redraw } from "../core/focus.js";
import { count, mhz, seconds } from "../core/format.js";
import { anchor, button, field, note } from "../core/parts.js";
import { active, channel, processing, refresh, watch } from "../core/recording-strip.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";
import { audible, changes, hearing, listenTo, stop } from "../core/live-mix.js";
import { livePlot, socketFor, unpack } from "../core/live-plot.js";

import { levels, modes, primarySquelch, receivers } from "../core/live-vfo.js";
const path = (radio) => `/live/radios/${encodeURIComponent(radio)}`;
const ready = (r) => ["listening", "recording"].includes(r?.state);
const busy = (r) => r.owner === "plan" || ["planned", "busy", "opening"].includes(r.state);
const views = new WeakMap();

function live(view, ctx) {
  const id = ctx.filters.processing?.[0];
  const meter = h("div", { class: "num", "aria-label": "Signal strength", role: "group" });
  const wall = h("div", { class: "live-wall" });
  let together = false;
  const others = new Map();
  const detail = h("section", { class: "card", hidden: true });
  const panel = h("div", { class: "live-panel" });
  const controls = h("div");
  const heard = h("b", { role: "status" });
  const history = h("section", { class: "card" });
  const { plot, reset, paint } = livePlot(() => radio(selected), (hz, width_hz) => {
    const r = radio(selected);
    if (ready(r) && !r.warning) change(selected, "tune", { hz, mode: r.mode, width_hz,
      ...(status.live_streams ? { slot: 0, squelch_dbfs: r.squelch_dbfs } : {}) });
  });
  const audio = h("audio");
  wall.append(plot);
  panel.append(controls, meter, wall, history);
  view.append(...ctx.head("Select a radio to control it. Listening and recording are separate.", heard), audio, detail, panel);
  let status, selected, listening, pending, stream, previous, lookup, shown;
  let finished = false;
  let here = false;
  const radio = (label) => status?.radios?.find((r) => r.radio === label);
  const drafts = new Map(); // Only edited fields override the latest service status.

  function silence(message) {
    listening = null;
    audio.removeAttribute("src");
    audio.load(); // release the endless stream, not the radio or its recording
    if (message) toast(message);
    draw();
  }
  for (const event of ["pause", "ended", "error"]) audio.addEventListener(event, () => {
    if (listening && (audio.paused || audio.error)) silence(audio.error || audio.ended ? "Live sound ended." : "");
  });
  audio.addEventListener("playing", () => draw());

  function listen(label) {
    if (status.live_streams) return listenTo(label);
    if (listening === label) return silence();
    listening = label;
    audio.src = `/api/v1${path(label)}/sound`;
    audio.play().catch(() => {
      if (listening === label && audio.paused) silence("Could not play live sound.");
    });
    draw();
  }

  function closeStream() {
    stream?.close();
    stream = undefined;
    reset();
  }

  function showWall() {
    const labels = together && status.live_streams ? status.radios.filter((r) => ready(r) && r.radio !== selected).map((r) => r.radio) : [];
    for (const [label, { card, socket, resetPlot }] of others) {
      if (labels.includes(label)) continue;
      resetPlot();
      socket.close();
      card.remove();
      others.delete(label);
    }
    for (const label of labels) {
      if (others.has(label)) {
        const { record } = others.get(label), r = radio(label);
        record.disabled = Boolean(pending || r.recording || r.warning);
        continue;
      }
      const { plot, paint, reset: resetPlot } = livePlot(() => radio(label), (hz, width_hz) => {
        const r = radio(label);
        if (ready(r) && !r.warning) change(label, "tune", { hz, mode: r.mode, width_hz, slot: 0, squelch_dbfs: r.squelch_dbfs });
      });
      const sound = button(`Toggle sound ${label}`, () => listenTo(label));
      const record = button(`Record ${label}`, () => change(label, "record", { seconds: Math.min(60, status.longest_s) }),
        { disabled: Boolean(pending || radio(label).recording || radio(label).warning) });
      const card = h("section", {}, h("h3", {}, label), plot, sound, record);
      drafts.set(label, drafts.get(label) ?? {});
      wall.append(card);
      const socket = socketFor(`${path(label)}/waterfall`);
      others.set(label, { card, socket, record, resetPlot });
      socket.onmessage = ({ data }) => { if (others.get(label)?.socket === socket) paint(unpack(data)); };
      socket.onclose = () => {
        if (others.get(label)?.socket !== socket) return;
        resetPlot();
        card.remove();
        others.delete(label);
      };
    }
  }

  function monitor(r) {
    showWall();
    if (!ready(r)) return closeStream();
    if (stream) return;
    if (status.live_streams) {
      const socket = stream = socketFor(`${path(selected)}/waterfall`);
      socket.onmessage = ({ data }) => { if (socket === stream) paint(unpack(data)); };
      socket.onclose = () => {
        if (socket !== stream) return;
        closeStream();
        toast("Live spectrum disconnected. Checking the radio.");
      };
      return;
    }
    const events = stream = new EventSource(`/api/v1${path(selected)}/events`);
    events.addEventListener("spectrum", (event) => {
      if (events === stream) paint(JSON.parse(event.data));
    });
    events.addEventListener("warning", () => {
      if (events === stream && !radio(selected).warning) refresh();
    });
    for (const kind of ["released", "lost", "error"]) events.addEventListener(kind, (event) => {
      if (events !== stream) return;
      closeStream();
      if (kind === "released") {
        toast(JSON.parse(event.data).reason);
        refresh();
      } else toast("Live spectrum disconnected. Checking the radio.");
    });
  }

  async function change(label, action, body) {
    if (pending) return;
    pending = label;
    draw();
    let started;
    try {
      const reply = await send("POST", `${path(label)}/${action}`, body);
      const draft = drafts.get(label);
      if (action === "record") {
        started = reply.recording;
        delete draft.seconds;
      } else if (action === "tune" && body.slot === 1) {
        delete draft.second;
        if (body.remove) stop(label, 1);
      } else if (action === "tune") {
        delete draft.squelch_dbfs;
        delete draft.mhz;
        delete draft.mode;
        delete draft.gain;
      }
      if (action === "release" || (action === "tune" && body.slot !== 1)) {
        delete draft.rfgr;
        delete draft.ifgr;
      }
    } catch (error) {
      toast(error.message);
    } finally {
      pending = null;
      await refresh(started);
    }
  }

  function tuner(r) {
    const label = r.radio;
    const draft = drafts.get(label) ?? {};
    drafts.set(label, draft);
    const off = busy(r) || Boolean(r.warning) || Boolean(pending);
    const recording = Boolean(r.recording);
    const playing = hearing(label) || listening === label;
    const stages = ready(r) && r.rf_steps?.length ? r : r.initial_reductions;
    const locked = recording || Boolean(r.second);
    const applied = r.rf_steps?.find(({ step }) => step === r.rfgr);
    // Until the radio opens we know only the configured step and step zero.
    const steps = stages && (r.rf_steps ?? [...new Set([stages.rfgr, 0])].map((step) => ({ step })));
    const range = r.usable_hz && r.centre_hz
      ? `${mhz(r.centre_hz - r.usable_hz / 2)} to ${mhz(r.centre_hz + r.usable_hz / 2)}` : "the current band";
    const reason = busy(r) ? r.state === "opening" ? "The radio is opening." : "This radio is busy with a plan."
      : recording ? `While recording, choose a channel that fits within ${range}. Gain and release are locked.`
      : !ready(r) ? "Tune this radio before listening or recording." : "";
    const form = h("form", { class: "live-controls controls", on: {
      input: ({ target }) => { draft[target.name] = target.value; },
    } },
      field("Frequency (MHz)", { id: "live-mhz", name: "mhz", type: "number", required: true, min: 0.000001, max: 100000, step: 0.000001,
        disabled: off, value: draft.mhz ?? (r.hz ? r.hz / 1e6 : "") }),
      field("Mode", { id: "live-mode", name: "mode", options: status.live_streams ? modes : modes.slice(0, 4), value: draft.mode ?? r.mode, disabled: off }),
      status.live_streams && primarySquelch(r, draft, off),
      stages && field("RF attenuation", { id: "live-rfgr", name: "rfgr", disabled: off || locked,
        options: steps.map(({ step, db }) => [step, db == null ? `Step ${step}` : `Step ${step} (≈${db} dB)`]),
        value: locked ? stages.rfgr : draft.rfgr ?? stages.rfgr }),
      stages && stages.ifgr != null && field("IF attenuation (dB)", { id: "live-ifgr", name: "ifgr", type: "number", required: true,
        min: 20, max: 59, step: 1, disabled: off || locked, value: locked ? stages.ifgr : draft.ifgr ?? stages.ifgr }),
      applied && h("span", {}, `Applied: RF step ${r.rfgr} (≈${applied.db} dB), ${r.ifgr == null ? "IF automatic" : `IF ${r.ifgr} dB`}`),
      ready(r) && !stages && r.gains?.length > 0 && field("RF gain", { id: "live-gain", name: "gain", options: r.gains.map((g) => [g, String(g)]),
        value: recording ? r.gain : draft.gain ?? r.gain, disabled: off || recording }),
      h("button", { id: "live-tune", type: "submit", class: "btn", disabled: off }, "Tune"),
      button("Release", () => change(label, "release"), { disabled: off || recording || !ready(r) }),
      button(playing ? "Stop listening" : "Listen", () => listen(label),
        { cls: "main", icon: playing ? "pause" : "play", disabled: !ready(r) || Boolean(pending) }),
      h("span", { class: "grow" }));
    form.onsubmit = (event) => {
      event.preventDefault();
      if (off) return;
      const body = { hz: Math.round(form.elements.mhz.value * 1e6), mode: form.elements.mode.value };
      if (ready(r) && body.mode === r.mode && r.width_hz != null) body.width_hz = r.width_hz;
      if (status.live_streams) Object.assign(body, { slot: 0, squelch_dbfs: Number(form.elements.squelch_dbfs.value) });
      if (!recording && form.elements.gain && draft.gain !== undefined) body.gain = Number(form.elements.gain.value);
      if (stages && !locked && (draft.rfgr !== undefined || draft.ifgr !== undefined)) {
        body.rfgr = Number(form.elements.rfgr.value);
        if (form.elements.ifgr) body.ifgr = form.elements.ifgr.valueAsNumber;
      }
      change(label, "tune", body);
    };
    const cannot = off || !ready(r) || recording;
    const duration = field("Seconds", { id: "live-seconds", name: "seconds", type: "number", value: draft.seconds ?? Math.min(60, status.longest_s),
      min: 1, max: status.longest_s, required: true, disabled: cannot });
    const input = $("input", duration);
    form.append(duration, button(`Record ${label}`, () => {
      if (input.reportValidity()) change(label, "record", { seconds: input.valueAsNumber });
    }, { disabled: cannot }));
    const notices = [r.reason, r.warning?.message || (r.next_planned && `Next plan: ${full(r.next_planned)}.`), reason,
      pending && `Waiting for ${pending}…`].filter(Boolean);
    return [notices.length ? note(notices.join(" ")) : "", form,
      ...(status.live_streams && r.vfo ? [receivers(r, draft, off, (body) => change(label, "tune", body))] : [])];
  }

  function draw() {
    if (!here || !status) return;
    const r = radio(selected);
    const sound = audible().length ? `Hearing ${audible().join(", ")}` : listening ? `${audio.readyState < 2 ? "Connecting to" : "Hearing"} ${listening}` : "Live sound off";
    if (heard.textContent !== sound) heard.textContent = sound;
    meter.textContent = levels(r);
    const key = JSON.stringify([status.available, status.reason, status.radios, status.recordings, status.longest_s, selected, listening, pending, hearing(selected), hearing(selected, 1), together],
      (name, value) => ["levels", "overload"].includes(name) ? undefined : value);
    if (key === previous) return;
    previous = key;
    if (!r) {
      history.hidden = true;
      controls.replaceChildren(h("section", { class: "state off" }, h("h2", {}, "Live radio is unavailable"),
        h("p", {}, status.reason || "No radios are available."), h("div", { class: "acts" },
          button("Check again", () => refresh()), anchor("Search saved items", link("search")))));
      return;
    }
    const cards = status.radios.map((one) => h("button", { type: "button", class: "card", "aria-pressed": String(one === r),
      "data-name": `select-${one.radio}`, on: { click() {
        if (selected === one.radio) return;
        selected = one.radio;
        closeStream();
        draw();
        monitor(one);
      } } }, h("b", {}, one.radio), one.hz ? channel(one) : "Not tuned", h("span", { class: "quiet small" }, one.state)));
    redraw(() => {
      controls.replaceChildren(h("div", { class: "cards live-radios" }, cards),
        h("div", { class: "acts" }, h("h2", {}, `Selected: ${selected}`),
          status.live_streams && status.radios.length > 1 && button("Show tuned radios together", () => { together = !together; showWall(); draw(); }, { pressed: together }),
          listening && listening !== selected && button(`Stop listening to ${listening}`, () => silence(), { cls: "small" })), ...tuner(r));
      history.hidden = !status.recordings.length;
      history.replaceChildren(h("h2", {}, "Recent recordings"), ...status.recordings.map((one) =>
        h("div", { class: "acts" }, h("b", {}, one.radio), channel(one), h("span", { class: "quiet" }, full(one.began || one.asked)),
          h("span", { class: "grow" }), one.state, anchor("Processing", processing(one.id), { cls: "btn small" }))));
    });
  }

  async function progress() {
    if (!id || lookup || finished || !/^[A-Za-z0-9_-]{1,120}$/.test(id)) return;
    detail.hidden = false;
    const controller = lookup = new AbortController();
    const { signal } = controller;
    try {
      const { recording: one } = await get(`/live/recordings/${id}`, {}, signal);
      const parts = one.processing.map(({ state }, i) => `Part ${i + 1}: ${state}`);
      const saved = !active(one) && one.state !== "failed";
      const { recordings, problem } = saved
        ? await get(`/live/recordings/${id}/saved`, {}, signal).catch((error) => ({ recordings: [], problem: error.message }))
        : { recordings: [] };
      const key = JSON.stringify([one, recordings, problem]);
      if (signal.aborted || key === shown) return;
      shown = key;
      finished = one.state === "failed" || (saved && recordings.length === one.parts.length &&
        recordings.length > 0 && one.processing.length === recordings.length && one.processing.every((part) => part.state === "done"));
      detail.replaceChildren(h("h2", {}, `Processing: ${one.radio} · ${one.state}`),
        h("p", {}, `${channel(one)} · ${full(one.began || one.asked)} · ${seconds(one.recorded_s)} `, one.reason),
        saved && h("p", {}, `Dropped samples: ${Number.isInteger(one.dropped) && one.dropped >= 0 ? count(one.dropped) : "not counted"}`),
        one.save_note ? h("p", {}, one.save_note) : "",
        h("p", {}, parts.join(" · ")),
        ...recordings.map((recording, i) => anchor(`See items from recording ${i + 1}`, link("search", { filters: { recording } }))),
        problem || (saved && !recordings.length ? "Waiting for saved items." : ""));
    } catch (error) {
      if (!signal.aborted) {
        shown = undefined;
        detail.textContent = error.message;
      }
    } finally {
      if (lookup === controller) lookup = null;
    }
  }

  function resume() {
    here = true;
    changes.addEventListener("change", draw);
    watch((found) => {
      status = found;
      if (found.available && !radio(selected)) {
        closeStream();
        selected = status.radios[0]?.radio;
        // A frequency jump proposes a draft. Only pressing Tune can change the radio.
        const hz = Number(ctx.filters.hz?.[0]);
        if (selected && !drafts.size && Number.isInteger(hz) && hz > 0 && hz <= 1e11) {
          drafts.set(selected, { mhz: hz / 1e6 });
        }
      }
      if (found.available) for (const r of found.radios) {
        if (!ready(r)) stop(r.radio);
        if (!ready(r) || !r.second) stop(r.radio, 1);
      }
      if (listening && !ready(radio(listening))) silence();
      draw();
      monitor(radio(selected));
      if (found.available) progress();
    });
  }
  function leave() {
    here = false;
    changes.removeEventListener("change", draw);
    watch(null);
    lookup?.abort();
    lookup = null;
    closeStream();
    for (const { card, socket, resetPlot } of others.values()) { resetPlot(); card.remove(); socket.close(); }
    others.clear();
    if (listening) silence();
  }
  ctx.signal.addEventListener("abort", () => { if (here) leave(); });
  views.set(view, { resume, leave });
  resume();
}

export default {
  title: "Live radio", styles: true, render: live,
  leave: (view) => views.get(view)?.leave(), resume: (view) => views.get(view)?.resume(),
};

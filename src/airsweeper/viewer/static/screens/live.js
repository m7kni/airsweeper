import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { $, h } from "../core/dom.js";
import { redraw } from "../core/focus.js";
import { mhz, seconds } from "../core/format.js";
import { anchor, button, field, note } from "../core/parts.js";
import { active, channel, processing, refresh, watch } from "../core/recording-strip.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";
import { colours, palettes } from "../core/waterfall.js";

const modes = ["nfm", "am", "usb", "lsb"].map((m) => [m, m.toUpperCase()]);
const path = (radio) => `/live/radios/${encodeURIComponent(radio)}`;
const ready = (r) => ["listening", "recording"].includes(r?.state);
const busy = (r) => r.owner === "plan" || ["planned", "busy", "opening"].includes(r.state);
const views = new WeakMap();

/** The highest bin in each pixel wins. Older services only send the peak trace. */
function spectrum(canvas, { low_hz, high_hz, db, mean }, hz, scale) {
  const c = canvas.getContext("2d");
  const { width, height } = canvas;
  const top = 110;
  c.drawImage(canvas, 0, top, width, height - top - 3, 0, top + 3, width, height - top - 3);
  c.clearRect(0, 0, width, top);
  const row = c.createImageData(width, 3);
  for (const [values, colour] of [[db, "#66baff"], [mean, "#71ebbb"]]) {
    if (!values?.length) continue;
    c.beginPath();
    for (let x = 0; x < width; x++) {
      const first = Math.floor(x * values.length / width);
      const end = Math.floor((x + 1) * values.length / width);
      let power = values[first];
      for (let i = first + 1; i < end; i++) power = Math.max(power, values[i]);
      const level = (power - scale.floor) / (scale.ceiling - scale.floor);
      c.lineTo(x, top * (1 - Math.max(0, Math.min(1, level))));
      if (values === db) row.data.set(scale.colours[Math.max(0, Math.min(255, Math.round(power) + 255))], x * 4);
    }
    c.strokeStyle = colour;
    c.stroke();
  }
  row.data.copyWithin(width * 4, 0, width * 4);
  row.data.copyWithin(width * 8, 0, width * 4);
  c.putImageData(row, 0, top);
  c.fillStyle = "#ffba42";
  c.fillRect(width * (hz - low_hz) / (high_hz - low_hz), 0, 2, top);
}

function live(view, ctx) {
  const id = ctx.filters.processing?.[0];
  const detail = h("section", { class: "card", hidden: true });
  const panel = h("div", { class: "live-panel" });
  const controls = h("div");
  const heard = h("b", { role: "status" });
  const history = h("section", { class: "card" });
  const canvas = h("canvas", { width: 1100, height: 330, role: "img", "aria-label": "Live spectrum and waterfall" });
  const limits = h("figcaption", { class: "acts num quiet small" });
  const scale = { palette: "Viridis", floor: -110, ceiling: -10, contrast: 1 };
  function setScale() {
    scale.colours = colours(scale, { level_low: -255, level_step: 1 });
    canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
  }
  setScale();
  const levels = h("div", { class: "live-controls controls", on: {
    change: ({ target }) => {
      scale[target.name] = target.name === "palette" ? target.value : Number(target.value);
      setScale();
    },
  } },
    field("Live palette", { name: "palette", options: palettes.map((p) => [p, p]), value: scale.palette }),
    field("Floor (dBFS)", { name: "floor", options: [-160, -130, -110, -90, -70].map((n) => [n, n]), value: scale.floor }),
    field("Ceiling (dBFS)", { name: "ceiling", options: [-60, -40, -20, -10, 0].map((n) => [n, String(n)]), value: scale.ceiling }));
  const plot = h("figure", { hidden: true }, canvas, limits, levels);
  const audio = h("audio");
  panel.append(controls, plot, history);
  view.append(...ctx.head("Select a radio to control it. Listening and recording are separate.", heard), audio, detail, panel);
  let status, selected, listening, pending, stream, band, previous, lookup, shown;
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
    stream = band = undefined;
    plot.hidden = true;
    canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
  }

  function monitor(r) {
    if (!ready(r)) return closeStream();
    if (stream) return;
    const events = stream = new EventSource(`/api/v1${path(selected)}/events`);
    events.addEventListener("spectrum", (event) => {
      if (events !== stream) return;
      const row = JSON.parse(event.data);
      if (!band || band.low_hz !== row.low_hz || band.high_hz !== row.high_hz) {
        band = row;
        canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
        limits.replaceChildren(mhz(row.low_hz), h("span", { class: "grow center" }, row.mean ? "Peak and mean · newest at the top" : "Spectrum and waterfall · newest at the top"), mhz(row.high_hz));
      }
      plot.hidden = false;
      spectrum(canvas, row, radio(selected).hz, scale);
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
      } else if (action === "tune") {
        delete draft.mhz;
        delete draft.mode;
        delete draft.gain;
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
      field("Mode", { id: "live-mode", name: "mode", options: modes, value: draft.mode ?? r.mode, disabled: off }),
      ready(r) && r.gains?.length > 0 && field("RF gain", { id: "live-gain", name: "gain", options: r.gains.map((g) => [g, String(g)]),
        value: recording ? r.gain : draft.gain ?? r.gain, disabled: off || recording }),
      h("button", { type: "submit", class: "btn", disabled: off }, "Tune"),
      button("Release", () => change(label, "release"), { disabled: off || recording || !ready(r) }),
      button(listening === label ? "Stop listening" : "Listen", () => listen(label),
        { cls: "main", icon: listening === label ? "pause" : "play", disabled: !ready(r) || Boolean(pending) }),
      h("span", { class: "grow" }));
    form.onsubmit = (event) => {
      event.preventDefault();
      if (off) return;
      const body = { hz: Math.round(form.elements.mhz.value * 1e6), mode: form.elements.mode.value };
      if (!recording && form.elements.gain && draft.gain !== undefined) body.gain = Number(form.elements.gain.value);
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
    return [notices.length ? note(notices.join(" ")) : "", form];
  }

  function draw() {
    if (!here) return;
    const r = radio(selected);
    const sound = listening ? `${audio.readyState < 2 ? "Connecting to" : "Hearing"} ${listening}` : "Live sound off";
    if (heard.textContent !== sound) heard.textContent = sound;
    const key = JSON.stringify([status.available, status.reason, status.radios, status.recordings, status.longest_s, selected, listening, pending]);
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
      if (listening && !ready(radio(listening))) silence();
      draw();
      monitor(radio(selected));
      if (found.available) progress();
    });
  }
  function leave() {
    here = false;
    watch(null);
    lookup?.abort();
    lookup = null;
    closeStream();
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

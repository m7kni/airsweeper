// A separate reading, never a replacement for the first. The server owns clip permission.
import { get, send } from "../core/api.js";
import { nextChange, version } from "../core/events.js";
import { h, styles } from "../core/dom.js";
import { apply, publicItem } from "../core/editing.js";
import { extraDecoders } from "../core/extra-decoders.js";
import { button } from "../core/parts.js";
import { full } from "../core/time.js";
import { about, words } from "./shared/item.js";

const label = (name, field) => h("label", {}, name, field);
const number = (min, max, value) => h("input", { type: "number", min, max, step: 1, value, required: true });
const choose = (pairs) => h("select", {}, pairs.map(([value, title]) => h("option", { value }, title)));
const disabled = (why) => h("div", {}, button("Run decoder", null, { disabled: true }),
  h("p", { class: "quiet small" }, `A spectrum shows levels, not samples. ${why}`));

function compare(item, run, note) {
  const { input, answer } = run;
  const first = new Map([...item.fields, ...Object.values(item.checks).flat(), ...item.signal, ...item.heard]
    .filter((part) => part.value != null).map((part) => [part.name, part]));
  const text = item.texts.find((part) => part.part === "message")?.text;
  first.set("text", { value: text });
  first.set("type", { value: item.type });
  const was = item.corrections.find((part) => part.field === "text")?.corrected ?? null;
  const adopt = async ({ currentTarget }) => {
    currentTarget.disabled = true;
    try {
      await apply({ items: [publicItem(item)], kind: "correction", subject: "text", value: answer.text, was }, note);
    } catch (error) {
      note.textContent = error.message;
      currentTarget.disabled = false;
    }
  };
  const names = new Set(["text", "checked", "type", ...Object.keys(answer), ...first.keys()]);
  names.delete("version");
  const parts = [h("p", { class: "small" }, `${input.decoder.toUpperCase()} v${answer.version} · ${input.mode} · ${input.offset_hz} Hz · ${input.start_ms} to ${input.end_ms} ms`),
    h("table", { "aria-label": "Decode comparison" },
      h("thead", {}, h("tr", {}, ["Field", "Original", "Second"].map((title) => h("th", {}, title)))),
      h("tbody", {}, [...names].map((name) => {
        const part = first.get(name), before = part?.value, after = answer[name];
        const changed = name === "type" ? before?.toLowerCase() !== after?.toLowerCase()
          : (before ?? null) !== (after ?? null);
        return h("tr", { class: changed ? "different" : "" }, h("th", { scope: "row" }, name.replaceAll("_", " ")),
          h("td", {}, before == null ? "–" : words(part)),
          h("td", {}, changed && h("strong", { "aria-label": "Different" }, "≠ "), after == null ? "–" : String(after)));
      })))];
  if (answer.text && answer.text !== text && answer.text !== was) {
    parts.push(button("Adopt text as correction", adopt, { cls: "small" }));
  }
  return parts;
}

function form(item, path, state, signal) {
  const start = number(0, undefined, 0), end = number(100), offset = number(-3000, 3000, 0);
  const description = h("p", { class: "quiet small" });
  const clip = choose(state.clips.map((id, i) => [id, `Clip ${i + 1} · ${id.slice(0, 8)}`]));
  const decoder = choose([["pocsag", "POCSAG"], ["flex", "FLEX"]]);
  const mode = choose([["normal", "Normal IQ"], ["inverted", "Inverted IQ"]]);
  const audio = choose([["FM", "FM"], ["AM", "AM"]]);
  const note = h("p", { class: "small", role: "status" });
  const result = h("div"), history = h("div"), progress = h("div", { class: "acts" });
  const interval = () => ({ start_ms: start.valueAsNumber, end_ms: end.valueAsNumber, offset_hz: offset.valueAsNumber, clip: clip.value });
  let sound = null;
  const stop = () => {
    if (!sound) return;
    const context = sound;
    sound = null;
    preview.pause();
    preview.srcObject = null;
    context.close();
    play.textContent = "New listen";
  };
  // The player coordinates sound through in-page audio elements, not through Web Audio.
  const preview = h("audio", { hidden: true, on: { pause: () => { if (preview.paused) stop(); } } });
  signal.addEventListener("abort", stop, { once: true });
  const setEndMin = () => { end.min = start.validity.valid ? start.valueAsNumber + 100 : 100; };
  start.addEventListener("input", setEndMin);
  const setClip = () => {
    stop();
    const { length_ms, rate_hz } = state.formats[clip.value];
    start.max = length_ms - 100;
    start.value = 0;
    end.max = end.value = length_ms;
    setEndMin();
    description.textContent = `Stored clip · ${length_ms} ms · ${rate_hz / 1000} kHz`;
  };
  const listen = async () => {
    if (sound) { stop(); return; }
    if (!box.reportValidity()) return;
    let context = null;
    try {
      context = sound = new AudioContext();
      const output = context.createMediaStreamDestination();
      preview.srcObject = output.stream;
      play.textContent = "Stop listen";
      // Feed the stream during the click so playback can start before the samples arrive.
      const silence = context.createConstantSource();
      silence.offset.value = 0;
      silence.connect(output);
      silence.start();
      const [heard] = await Promise.all([
        send("POST", `${path}/listen`, { ...interval(), mode: audio.value }), preview.play(), context.resume(),
      ]);
      if (sound !== context || preview.paused) return;
      silence.stop();
      const pcm = new Float32Array(Uint8Array.from(atob(heard.pcm), (c) => c.charCodeAt(0)).buffer);
      const buffer = context.createBuffer(1, pcm.length, heard.rate);
      buffer.copyToChannel(pcm, 0);
      const player = context.createBufferSource();
      player.buffer = buffer;
      player.connect(output);
      player.onended = () => { if (sound === context) stop(); };
      player.start();
      note.textContent = `New listen · ${heard.mode} · same clip, not the original audio.`;
    } catch (error) {
      if (sound === context) { stop(); note.textContent = error.message; }
    }
  };
  const play = button("New listen", listen, { cls: "small" });
  const fail = (error) => { note.textContent = error.message; run.disabled = false; progress.replaceChildren(); };
  const watch = async (id) => {
    const cancel = button("Cancel run", async () => {
      cancel.disabled = true;
      try { await send("POST", `/jobs/${id}/cancel`); }
      catch (error) { note.textContent = error.message; cancel.disabled = false; }
    }, { cls: "small" });
    const meter = h("progress", { max: 3, "aria-label": "Decode progress" });
    run.disabled = true;
    progress.replaceChildren(meter, cancel);
    const poll = async () => {
      const before = version("job");
      const job = await get(`/jobs/${id}`, {}, signal);
      if (["running", "waiting"].includes(job.state)) {
        meter.max = job.total;
        meter.value = job.progress;
        note.textContent = job.state === "waiting" ? "Waiting for the decoder" : ["Preparing the decoder", "Reading samples", "Saving reading"][job.progress];
        if (before === version("job")) await nextChange("job", signal, 400);
        if (!signal.aborted) poll().catch(fail);
      } else {
        progress.replaceChildren();
        show(await get(path, {}, signal), id);
        run.disabled = false;
        note.textContent = job.error || `Run ${job.state}.`;
      }
    };
    await poll();
  };
  const run = button("Run decoder", null, { cls: "main" });
  run.type = "submit";
  const decode = async (event) => {
    event.preventDefault();
    if (run.disabled) return;
    run.disabled = true;
    note.textContent = "Checking samples";
    try {
      const job = await send("POST", path, { ...interval(), mode: mode.value, decoder: decoder.value });
      if (!signal.aborted) await watch(job.id);
    } catch (error) { fail(error); }
  };
  const show = (data, id) => {
    history.replaceChildren();
    result.replaceChildren();
    if (data.why) { stop(); box.replaceChildren(disabled(data.why)); return; }
    state = data;
    const done = data.runs.filter((one) => one.answer && one.input.clip === clip.value);
    if (!done.length) return;
    const select = choose(done.map((one, n) => [n, `${one.input.decoder.toUpperCase()} · ${full(one.made)}`]));
    select.selectedIndex = Math.max(0, done.findIndex((one) => one.id === id));
    const draw = () => result.replaceChildren(...compare(item, done[select.value], note));
    select.addEventListener("change", () => {
      const { input } = done[select.value];
      start.value = input.start_ms;
      end.value = input.end_ms;
      setEndMin();
      offset.value = input.offset_hz;
      mode.value = input.mode;
      decoder.value = input.decoder;
      draw();
    });
    if (done.length > 1) history.append(label("Recent readings", select));
    draw();
  };
  clip.addEventListener("change", () => { setClip(); show(state); });
  setClip();
  const box = h("form", { class: "redecode", on: { submit: decode } }, description,
    state.clips.length > 1 && label("Samples", clip),
    h("div", { class: "interval" }, label("Start (ms)", start), label("End (ms)", end), label("Offset (Hz)", offset)),
    h("div", { class: "interval" }, label("Decoder", decoder), label("Mode", mode), label("Listen", audio)),
    extraDecoders(signal, "viewer-flex", "FLEX extra decoder status"),
    h("div", { class: "acts" }, run, play), progress, note, history, result, preview);
  show(state);
  const active = state.runs.find((one) => ["running", "waiting"].includes(one.state));
  if (active) watch(active.id).catch(fail);
  return box;
}

export default {
  title: "Decode again", fold: true,
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found) return null;
    if (found.encrypted) return disabled(found.reason);
    if (found.kind !== "message") return disabled("Choose a POCSAG or FLEX message.");
    const path = `/redecode/${found.recording}/${found.key}`;
    const state = await ctx.load(path, {});
    if (state.why) return disabled(state.why);
    await styles("panel/redecode.css");
    return ctx.signal.aborted ? null : form(found, path, state, ctx.signal);
  },
};

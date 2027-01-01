import { inform } from "./dialog.js";
import { h } from "./dom.js";
import { button, check, field } from "./parts.js";
import { keep, settings } from "./settings.js";

const volume = () => Number.isFinite(settings.volume) ? Math.min(1, Math.max(0, settings.volume)) : 1;
const bound = (number, min, max) => Math.min(max, Math.max(min, number));
const limit = (name, fallback, min, max) => Number.isFinite(settings[name]) ? bound(settings[name], min, max) : fallback;
const highHz = () => limit("highpassHz", 300, 20, 19_999);
const lowHz = () => Math.max(highHz() + 1, limit("lowpassHz", 3400, 21, 20_000));
const notchHz = () => limit("notchHz", 50, 20, 20_000);

/** One graph for the lifetime of the media element. Start or wake it during a user gesture. */
export function mixer(audio) {
  let graph;
  let unavailable = !window.AudioContext;
  let dialog;
  const barVolume = volumeField();
  const mute = button("Mute", toggleMute, { cls: "small", pressed: Boolean(settings.mute) });
  const node = h("div", { class: "player-volume" }, barVolume, mute);

  function save(changes) {
    keep(changes);
    apply(Object.keys(changes).some((name) => ["highpass", "lowpass", "notch", "agc"].includes(name)));
    for (const field of [barVolume, dialog?.volume]) {
      if (field) field.querySelector("input").value = Math.round(volume() * 100);
    }
    mute.setAttribute("aria-pressed", String(Boolean(settings.mute)));
    if (dialog) dialog.mute.querySelector("input").checked = Boolean(settings.mute);
  }

  function toggleMute() { save({ mute: !settings.mute }); }

  function volumeField() {
    return field("Volume", { type: "range", min: 0, max: 100, value: Math.round(volume() * 100),
      on: { input: ({ target }) => save({ volume: Number(target.value) / 100 }) } });
  }

  function apply(reconnect = true) {
    if (!graph) {
      audio.volume = volume();
      audio.muted = Boolean(settings.mute);
      return;
    }
    const { input, high, low, notch, compressor, output, context } = graph;
    high.frequency.value = highHz();
    low.frequency.value = lowHz();
    notch.frequency.value = notchHz();
    if (reconnect) {
      for (const node of [input, high, low, notch, compressor]) node.disconnect();
      let last = input;
      if (settings.highpass) last = last.connect(high);
      if (settings.lowpass) last = last.connect(low);
      if (settings.notch) last = last.connect(notch);
      if (settings.agc) last = last.connect(compressor);
      last.connect(output);
    }
    output.gain.setTargetAtTime(settings.mute ? 0 : volume(), context.currentTime, 0.005);
  }

  function start() {
    if (!graph && !unavailable) {
      try {
        const context = new AudioContext();
        const high = context.createBiquadFilter();
        const low = context.createBiquadFilter();
        const notch = context.createBiquadFilter();
        const compressor = context.createDynamicsCompressor();
        const output = context.createGain();
        high.type = "highpass";
        low.type = "lowpass";
        notch.type = "notch";
        notch.Q.value = 12;
        compressor.ratio.value = 4;
        output.connect(context.destination);
        const input = context.createMediaElementSource(audio);
        graph = { context, input, high, low, notch, compressor, output };
        audio.volume = 1;
        audio.muted = false;
        output.gain.value = settings.mute ? 0 : volume();
      } catch {
        unavailable = true; // The native controls still work without Web Audio.
      }
      apply();
    }
    if (graph && graph.context.state !== "running") graph.context.resume().catch(() => {});
  }

  function show(actions) {
    start();
    const option = (label, name) => check(label, {
      checked: Boolean(settings[name]), disabled: unavailable && name !== "mute",
      on: { change: ({ target }) => save({ [name]: target.checked }) },
    });
    const frequency = (label, name, value, min, max) => field(label, {
      type: "number", value: value(), min, max, step: 1, disabled: unavailable,
      on: { change: ({ target }) => {
        const number = target.valueAsNumber;
        if (Number.isFinite(number)) {
          const lower = name === "lowpassHz" ? highHz() + 1 : min;
          const upper = name === "highpassHz" ? lowHz() - 1 : max;
          save({ [name]: bound(Math.round(number), lower, upper) });
        }
        target.value = value();
      } },
    });
    const controls = { volume: volumeField(), mute: option("Mute", "mute") };
    dialog = controls;
    const box = inform("Audio controls", actions, controls.volume, controls.mute,
      option("High-pass filter", "highpass"), frequency("High-pass cutoff (Hz)", "highpassHz", highHz, 20, 19_999),
      option("Low-pass filter", "lowpass"), frequency("Low-pass cutoff (Hz)", "lowpassHz", lowHz, 21, 20_000),
      option("Notch filter", "notch"), frequency("Notch frequency (Hz)", "notchHz", notchHz, 20, 20_000),
      option("Automatic gain control (compress loud sounds)", "agc"),
      h("p", { class: "small quiet" }, unavailable ? "Audio filters are unavailable in this browser." : "These choices apply to every call in this browser."));
    box.addEventListener("close", () => { if (dialog === controls) dialog = undefined; }, { once: true });
  }

  apply();
  return { start, show, node, toggleMute };
}

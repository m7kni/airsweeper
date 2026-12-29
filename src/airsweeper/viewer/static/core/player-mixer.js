import { inform } from "./dialog.js";
import { h } from "./dom.js";
import { check, field } from "./parts.js";
import { keep, settings } from "./settings.js";

const volume = () => Number.isFinite(settings.volume) ? Math.min(1, Math.max(0, settings.volume)) : 1;

/** One graph for the lifetime of the media element. Start or wake it during a user gesture. */
export function mixer(audio) {
  let graph;
  let unavailable = !window.AudioContext;

  function apply(reconnect = true) {
    if (!graph) {
      audio.volume = volume();
      audio.muted = Boolean(settings.mute);
      return;
    }
    const { input, high, low, compressor, output, context } = graph;
    if (reconnect) {
      for (const node of [input, high, low, compressor]) node.disconnect();
      let last = input;
      if (settings.highpass) last = last.connect(high);
      if (settings.lowpass) last = last.connect(low);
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
        const compressor = context.createDynamicsCompressor();
        const output = context.createGain();
        high.type = "highpass";
        high.frequency.value = 300;
        low.type = "lowpass";
        low.frequency.value = 3400;
        compressor.ratio.value = 4;
        output.connect(context.destination);
        const input = context.createMediaElementSource(audio);
        graph = { context, input, high, low, compressor, output };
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
    const save = (changes) => {
      keep(changes);
      apply(!("volume" in changes || "mute" in changes));
    };
    const option = (label, name) => check(label, {
      checked: Boolean(settings[name]), disabled: unavailable && name !== "mute",
      on: { change: ({ target }) => save({ [name]: target.checked }) },
    });
    inform("Audio controls", actions,
      field("Volume", { type: "range", min: 0, max: 100, value: Math.round(volume() * 100),
        on: { input: ({ target }) => save({ volume: Number(target.value) / 100 }) } }),
      option("Mute", "mute"),
      option("High-pass filter (300 Hz)", "highpass"),
      option("Low-pass filter (3400 Hz)", "lowpass"),
      option("Automatic gain control (compress loud sounds)", "agc"),
      h("p", { class: "small quiet" }, unavailable ? "Audio filters are unavailable in this browser." : "These choices apply to every call in this browser."));
  }

  apply();
  return { start, show };
}

// A preview is a normal audio element as far as the viewer player is concerned.
import { encode } from "./address.js";
import { h } from "./dom.js";
import { button, field } from "./parts.js";

// A panel can start a second preview before the first worker returns.
let stopActive;

/** Play only after an explicit click. Route all audio through the player's pause protocol. */
export function clipSound(clip, path, selection, signal) {
  const mode = field("Listen mode", { "aria-label": "Listen mode", options: ["NFM", "WFM", "AM", "USB", "LSB", "CW"].map((m) => [m, m]) });
  const preview = h("audio", { hidden: true });
  const note = h("span", { class: "small", role: "status" });
  const play = button("Listen to clip", listen, { cls: "small" });
  let current;
  function stop() {
    if (!current) return;
    const { context, worker } = current;
    current = null;
    if (stopActive === stop) stopActive = undefined;
    worker.terminate();
    preview.pause();
    preview.srcObject = null;
    void context.close();
    play.textContent = "Listen to clip";
    note.textContent = "";
  }
  async function listen() {
    if (current) { stop(); return; }
    if (signal.aborted) return;
    let context, playback;
    note.textContent = "";
    try {
      const selected = selection();
      context = new AudioContext();
      const worker = new Worker(new URL("./listen-worker.js", import.meta.url), { type: "module" });
      stopActive?.();
      current = playback = { context, worker };
      stopActive = stop;
      play.textContent = "Stop clip";
      const output = context.createMediaStreamDestination();
      preview.srcObject = output.stream;
      const quiet = context.createConstantSource();
      quiet.offset.value = 0;
      quiet.connect(output);
      quiet.start();
      const name = mode.querySelector("select").value;
      const url = `/api/v1${path}/clip.sigmf-data?${encode(selected.params)}`;
      const samples = new Promise((resolve, reject) => {
        worker.onmessage = ({ data }) => data.error ? reject(Error(data.error)) : resolve(data.pcm);
        worker.onerror = () => reject(Error("Cannot prepare this preview."));
        worker.postMessage({ ...selected, url, clip, mode: name, outputRate: context.sampleRate });
      });
      const [pcm] = await Promise.all([samples, preview.play(), context.resume(),
        context.audioWorklet?.addModule(new URL("./preview-output.js", import.meta.url))]);
      if (current?.context !== context) return;
      quiet.stop();
      const done = () => { if (current?.context === context) stop(); };
      if (context.audioWorklet) {
        const node = new AudioWorkletNode(context, "clip-preview");
        node.port.onmessage = done;
        node.port.postMessage(pcm, [pcm.buffer]);
        node.connect(output);
      } else {
        // Plain HTTP on a local network has no AudioWorklet.
        const source = context.createBufferSource();
        source.buffer = context.createBuffer(1, pcm.length, context.sampleRate);
        source.buffer.copyToChannel(pcm, 0);
        source.onended = done;
        source.connect(output);
        source.start();
      }
      note.textContent = `${name} preview · up to 30 s`;
    } catch (error) {
      if (playback && current !== playback) return;
      if (playback) stop();
      else if (context) void context.close();
      note.textContent = error.message;
    }
  }
  preview.addEventListener("pause", () => { if (preview.paused) stop(); });
  signal.addEventListener("abort", stop, { once: true });
  mode.addEventListener("change", stop);
  return h("div", { class: "acts" }, mode, play, preview, note);
}

import { encode } from "./address.js";
import { get, send } from "./api.js";
import { bitBench } from "./bit-bench.js";
import { clipSound } from "./clip-sound.js";
import { button, field } from "./parts.js";
import { h, svg } from "./dom.js";

function chart(name, path, scatter = false) {
  const figure = svg("svg", { width: "100%", height: scatter ? 160 : 70, viewBox: scatter ? "0 0 160 160" : "0 0 800 70",
    preserveAspectRatio: scatter ? "xMidYMid meet" : "none", role: "img", "aria-label": name },
    svg("path", { stroke: "currentColor", fill: "none", d: path, "stroke-width": 1.5, "vector-effect": "non-scaling-stroke" }));
  const toggle = h("input", { type: "checkbox", checked: true, on: { change() { figure.style.display = toggle.checked ? "" : "none"; } } });
  return h("div", {}, h("label", {}, toggle, name), figure);
}

function waveform(name, series, unit) {
  const known = series.filter(Number.isFinite), lo = Math.min(...known), hi = Math.max(...known);
  if (!known.length) return h("p", {}, `${name}: no data`);
  let pen = "M", path = "";
  series.forEach((n, index) => {
    if (n == null) { pen = "M"; return; }
    path += `${pen}${(800 * index / Math.max(1, series.length - 1)).toFixed(2)} ${(66 - 62 * (n - lo) / (hi - lo || 1)).toFixed(2)}`;
    pen = "L";
  });
  return chart(`${name} · ${lo.toFixed(2)} to ${hi.toFixed(2)} ${unit}`, path);
}

function scatter(name, dots) {
  const max = Math.max(1e-12, ...dots.flat().map(Math.abs));
  return chart(name, dots.map(([x, y]) => `M${(80 + 76 * x / max).toFixed(2)} ${(80 - 76 * y / max).toFixed(2)}h1`).join(""), true);
}

/** Show the selected time and band. Fetch the whole retained clip only on request. */
export function inspection({ clip, rate, path, query, one }, signal) {
  const plots = h("div"), points = h("div"), bench = bitBench();
  const traceStatus = h("div", { role: "status" }), iqStatus = h("div", { role: "status" });
  const scheme = field("Slicer", { options: [["FSK", "FSK"], ["ASK", "ASK"]] });
  const speed = h("input", { type: "number", min: 1, max: clip.rate_hz / 2, step: "any", placeholder: "Auto" });
  const details = h("details", {}, h("summary", {}, "Inspect samples"),
    h("p", { class: "quiet small" }, "IQ uses the whole clip download. Check the suggested rate against the eye or enter your own."),
    h("div", { class: "acts" }, scheme, h("label", {}, "Eye rate (baud) ", speed)), traceStatus, plots, points, iqStatus, bench.element);
  const settings = field("Polarity", { options: [["normal", "Normal"], ["inverted", "Inverted"]] });
  const packet = h("textarea", { rows: 3, maxlength: 4096, "aria-label": "Packet TOML" });
  const results = h("div", { role: "status" });
  function selection() {
    const { start, stop, lower, upper } = one;
    if (![start, stop, lower, upper].every(Number.isSafeInteger) || !(start >= one.first && stop <= one.first + one.samples && start < stop && lower >= one.low && upper <= one.high && lower < upper)) throw Error("Check the cursor range.");
    const first = Math.floor((start - clip.first) * clip.rate_hz / rate);
    const count = Math.ceil((stop - clip.first) * clip.rate_hz / rate) - first;
    return { first, count, frequency: Math.round((lower + upper) / 2), params: { ...query, clip: clip.clip, first: start, samples: stop - start } };
  }
  const sound = clipSound(clip, path, selection, signal);
  const decode = button("Run all readers", async () => {
    const version = id;
    decode.disabled = true;
    results.textContent = "Reading the selected range…";
    try {
      const { params, frequency } = selection();
      const guard = one.key || query.guard;
      const location = new URLSearchParams({ first: params.first, samples: params.samples, frequency, clip: clip.clip });
      if (guard) location.set("guard", guard);
      const body = { mode: settings.querySelector("select").value, packet: packet.value };
      const { readers, hits } = await send("POST", `/recordings/${encodeURIComponent(clip.recording)}/read-clip?${location}`, body);
      if (signal.aborted || version !== id) return;
      results.replaceChildren(h("p", {}, `Samples ${params.first} to ${params.first + params.samples} · ${readers.join(", ")} · ${hits.length} hits`),
        ...hits.map((hit) => h("p", {}, `${hit.type} (${hit.certainty}) · ${Object.entries(hit.facts).map(([k, v]) => `${k}: ${v}`).join(" · ")}`)));
    } catch (error) { if (!signal.aborted && version === id) results.textContent = error.message; }
    finally { decode.disabled = false; }
  });
  let worker, flight, id = 0, timer;
  function clearSelection() {
    sound.querySelector("audio").pause();
    results.replaceChildren();
    bench.set("");
    points.replaceChildren();
    iqStatus.textContent = "";
  }
  function stop() {
    clearTimeout(timer);
    flight?.abort();
    worker?.terminate();
    worker = null;
    id++;
    plots.replaceChildren();
    traceStatus.textContent = "";
    clearSelection();
  }
  function run() {
    if (!details.open || signal.aborted) return;
    const { start, stop: end, lower, upper } = one;
    if (![start, end, lower, upper].every(Number.isSafeInteger) || start < one.first || end > one.first + one.samples
        || start >= end || lower < one.low || upper > one.high || lower >= upper || !speed.validity.valid) {
      stop();
      traceStatus.textContent = "Check the time, band and eye rate.";
      return;
    }
    const params = { first: start, samples: end - start, clip: clip.clip };
    const frequency = Math.round((lower + upper) / 2);
    const width = Math.min(upper - lower, Math.min(clip.rate_hz, clip.usable_hz) - 2 * Math.abs(frequency - clip.centre_hz));
    if (width <= 0) {
      traceStatus.textContent = "Move the band away from the clip edge.";
      return;
    }
    if (traceStatus.textContent !== "Measuring…") traceStatus.textContent = "Measuring…";
    const traceParams = { ...params, frequency, width, guard: one.key || query.guard || undefined, points: 2048 };
    flight = new AbortController();
    const active = flight.signal;
    get(`/recordings/${encodeURIComponent(clip.recording)}/trace`, traceParams, active).then((trace) => {
      if (active.aborted) return;
      if (trace.clip !== clip.clip || trace.source !== "raw" || !trace.whole || trace.silent.length) throw Error("No continuous trace for this band.");
      plots.replaceChildren(waveform("Amplitude", trace.strength_db, "dB"),
        waveform("Instantaneous frequency", trace.frequency_hz, "Hz"), waveform("Phase", trace.phase_radians, "rad"));
      traceStatus.textContent = `${trace.width_hz} Hz wide · ${(start / rate).toFixed(6)} to ${(end / rate).toFixed(6)} s`;
    }).catch((e) => { if (!active.aborted) traceStatus.textContent = e.message; });
    let url;
    if (!worker) {
      url = `/api/v1${path}/clip.sigmf-data?${encode({ ...query, ...params })}`;
      let samplesWorker;
      try {
        samplesWorker = new Worker(new URL("./iq-worker.js", import.meta.url), { type: "module" });
      } catch {
        iqStatus.textContent = "Could not start the samples worker.";
        return;
      }
      worker = samplesWorker;
      worker.onerror = () => {
        if (worker !== samplesWorker) return;
        worker.terminate();
        worker = null;
        iqStatus.textContent = "Could not start the samples worker.";
      };
      worker.onmessage = ({ data }) => {
        if (data.id !== id) return;
        if (data.error) { iqStatus.textContent = data.error; return; }
        points.replaceChildren(scatter("IQ constellation", data.dots));
        if (data.eye.length) points.append(scatter("Eye diagram", data.eye));
        iqStatus.textContent = data.bits ? `${Number(data.baud.toFixed(2))} baud · ${data.bits.length} candidate bits (up to 8192)`
          : "No clear transitions or too few samples. Check the rate.";
        bench.set(data.bits);
      };
    }
    worker.postMessage({ id: ++id, url, clip, rate, start, stop: end, lower, upper, baud: Number(speed.value),
      modulation: scheme.querySelector("select").value });
  }
  function refresh() {
    if (!details.open) return;
    id++;
    flight?.abort();
    clearTimeout(timer);
    traceStatus.textContent = "Measuring…";
    plots.replaceChildren();
    clearSelection();
    timer = setTimeout(run, 150);
  }
  signal.addEventListener("abort", stop, { once: true });
  speed.addEventListener("input", refresh);
  scheme.addEventListener("change", refresh);
  details.addEventListener("toggle", () => details.open ? run() : stop());
  details.append(sound, h("div", { class: "acts" }, settings, h("label", {}, "Packet TOML (optional) ", packet), decode), results);
  return { element: details, refresh };
}

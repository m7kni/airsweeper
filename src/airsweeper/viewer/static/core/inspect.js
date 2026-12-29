import { encode } from "./address.js";
import { get } from "./api.js";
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
  const plots = h("div"), points = h("div");
  const speed = h("input", { type: "number", min: 1, max: clip.rate_hz / 2, step: "any", placeholder: "Optional" });
  const details = h("details", {}, h("summary", {}, "Inspect samples"),
    h("p", { class: "quiet small" }, "IQ uses the whole clip download. Enter a rate to fold frequency over two periods."),
    h("label", {}, "Eye rate (baud) ", speed), plots, points);
  let worker, flight, id = 0, timer;
  function stop() {
    clearTimeout(timer);
    flight?.abort();
    worker?.terminate();
    worker = null;
    id++;
    plots.replaceChildren();
    points.replaceChildren();
  }
  function run() {
    if (!details.open || signal.aborted) return;
    const { start, stop: end, lower, upper } = one;
    if (![start, end, lower, upper].every(Number.isSafeInteger) || start < one.first || end > one.first + one.samples
        || start >= end || lower < one.low || upper > one.high || lower >= upper || !speed.validity.valid) {
      stop();
      plots.textContent = "Check the time, band and eye rate.";
      return;
    }
    const params = { first: start, samples: end - start, clip: clip.clip };
    const frequency = Math.round((lower + upper) / 2);
    const width = Math.min(upper - lower, Math.min(clip.rate_hz, clip.usable_hz) - 2 * Math.abs(frequency - clip.centre_hz));
    if (width <= 0) {
      plots.textContent = "Move the band away from the clip edge.";
      return;
    }
    const traceParams = { ...params, frequency, width, guard: one.key || query.guard || undefined, points: 2048 };
    flight = new AbortController();
    const active = flight.signal;
    get(`/recordings/${encodeURIComponent(clip.recording)}/trace`, traceParams, active).then((trace) => {
      if (active.aborted) return;
      if (trace.clip !== clip.clip || trace.source !== "raw" || !trace.whole || trace.silent.length) throw Error("No continuous trace for this band.");
      plots.replaceChildren(h("p", {}, `${trace.width_hz} Hz wide · ${(start / rate).toFixed(6)} to ${(end / rate).toFixed(6)} s`),
        waveform("Amplitude", trace.strength_db, "dB"), waveform("Instantaneous frequency", trace.frequency_hz, "Hz"),
        waveform("Phase", trace.phase_radians, "rad"));
    }).catch((e) => { if (!active.aborted) plots.textContent = e.message; });
    let url;
    if (!worker) {
      url = `/api/v1${path}/clip.sigmf-data?${encode({ ...query, ...params })}`;
      worker = new Worker(new URL("./iq-worker.js", import.meta.url), { type: "module" });
      worker.onerror = () => { worker?.terminate(); worker = null; points.textContent = "Could not start the samples worker."; };
      worker.onmessage = ({ data }) => {
        if (data.id !== id) return;
        if (data.error) { points.textContent = data.error; return; }
        points.replaceChildren(scatter("IQ constellation", data.dots));
        if (data.eye.length) points.append(scatter("Eye diagram", data.eye));
        else if (speed.value) points.append(h("p", {}, "No frequency variation or too few samples for this rate."));
      };
    }
    worker.postMessage({ id: ++id, url, clip, rate, start, stop: end, lower, upper, baud: Number(speed.value) });
  }
  function refresh() {
    if (!details.open) return;
    id++;
    flight?.abort();
    clearTimeout(timer);
    plots.textContent = "Measuring…";
    points.replaceChildren();
    timer = setTimeout(run, 150);
  }
  signal.addEventListener("abort", stop, { once: true });
  speed.addEventListener("input", refresh);
  details.addEventListener("toggle", () => details.open ? run() : stop());
  return { element: details, refresh };
}

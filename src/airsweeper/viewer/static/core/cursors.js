// Both plots have the same time axis. Cursor times are sample boundaries on the recording clock.
import { h, svg } from "./dom.js";
import { field, fieldErrors } from "./parts.js";
import { HEIGHT, WIDTH, axes, painter, rawPicture } from "./waterfall.js";

const concise = (number) => Number(number.toPrecision(6));
const ms = (seconds) => `${concise(seconds * 1000)} ms`;
const layer = () => svg("svg", { viewBox: `0 0 ${WIDTH} ${HEIGHT}`, preserveAspectRatio: "none", "aria-hidden": "true" });

function waveform(trace, scale) {
  // A missing frequency breaks the line rather than joining two different bursts.
  let path = "", pen = "M";
  trace.frequency_hz.forEach((hz, i) => {
    if (hz === null) { pen = "M"; return; }
    const y = scale.y(trace.first_point_second + i * trace.point_seconds);
    path += `${pen}${scale.x(hz).toFixed(2)} ${y.toFixed(2)}`;
    pen = "L";
  });
  return svg("path", { d: path, class: "ms-wave" });
}

/** Draw a checked trace beside the waterfall, and edit the selection without rereading samples. */
export function cursors(one, rate, trace, image, appearance) {
  const { first, samples, low, high } = one;
  const view = { t0: first / rate, t1: (first + samples) / rate, f0: low, f1: high };
  const scale = axes(view);
  const plot = h("canvas", { width: WIDTH, height: HEIGHT, "aria-hidden": "true" });
  const paint = painter(plot), tile = rawPicture(image);
  const colour = () => paint(tile, view, { ...appearance, contrast: one.contrast });
  colour();
  const lines = layer(), wave = layer();
  const output = h("output", { "aria-label": "Rate estimate" });
  const selection = h("p", { class: "small live-empty", role: "status", "aria-label": "Selection" });
  const problem = h("p", { class: "small problem", role: "alert" });
  const errors = fieldErrors(problem);
  const controls = h("div", { class: "ms-inputs" });
  const inputs = {};
  const time = (key) => key === "start" || key === "stop";
  function invalidInputs() {
    const invalid = Object.values(inputs).filter((input) => !input.validity.valid);
    for (const [from, to] of [["start", "stop"], ["lower", "upper"]]) {
      if (inputs[from].validity.valid && inputs[to].validity.valid && !(one[from] < one[to])) {
        invalid.push(inputs[from], inputs[to]);
      }
    }
    return invalid;
  }
  function number(key, label, min, max) {
    const wrap = field(label, { value: one[key] ?? "", type: "number", min, max, required: key !== "symbols" });
    const input = inputs[key] = wrap.querySelector("input");
    input.addEventListener("input", () => {
      one[key] = input.value === "" ? null : input.valueAsNumber;
      update();
    });
    return wrap;
  }
  controls.append(number("start", "Start sample", first, first + samples - 1), number("stop", "Stop sample", first + 1, first + samples),
    number("lower", "Lower Hz", low, high - 1), number("upper", "Upper Hz", low + 1, high), number("symbols", "Symbols", 1, 4096), output);

  function marker(key) {
    const horizontal = time(key);
    const line = svg("g", { class: horizontal ? "ms-time" : "ms-freq" });
    const d = horizontal ? `M0 0H${WIDTH}` : `M0 0V${HEIGHT}`;
    line.append(svg("path", { d, class: "ms-hit" }), svg("path", { d }));
    line.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      line.setPointerCapture(event.pointerId);
    });
    line.addEventListener("pointermove", (event) => {
      if (!line.hasPointerCapture(event.pointerId)) return;
      const box = lines.getBoundingClientRect();
      const at = horizontal ? rate * scale.second(HEIGHT * (event.clientY - box.top) / box.height)
        : scale.hz(WIDTH * (event.clientX - box.left) / box.width);
      const input = inputs[key];
      const min = key === "stop" ? one.start + 1 : key === "upper" ? one.lower + 1 : +input.min;
      const max = key === "start" ? one.stop - 1 : key === "lower" ? one.upper - 1 : +input.max;
      one[key] = Math.min(max, Math.max(min, Math.round(at)));
      input.value = one[key];
      update();
    });
    lines.append(line);
    return () => line.setAttribute("transform", horizontal ? `translate(0 ${scale.y(one[key] / rate)})` : `translate(${scale.x(one[key])} 0)`);
  }
  const move = ["start", "stop", "lower", "upper"].map(marker);
  const divisions = svg("path", { class: "ms-divisions" });
  wave.append(waveform(trace, scale), divisions);
  const resolution = trace.resolution_seconds;
  function update() {
    output.value = "";
    divisions.setAttribute("d", "");
    const invalid = invalidInputs();
    if (invalid.length) {
      selection.textContent = "";
      errors.show("Keep both pairs in order inside the view. Use a whole symbol count from 1 to 4096, or leave it blank.", ...invalid);
      return;
    }
    errors.clear();
    move.forEach((run) => run());
    const { start, stop, symbols } = one;
    const duration = (stop - start) / rate;
    selection.textContent = `From sample ${start} up to but not including ${stop}: ${ms(duration)}. From ${one.lower} to ${one.upper} Hz: ${one.upper - one.lower} Hz.`;
    const steps = symbols || 1;
    const marks = Array.from({ length: steps + 1 }, (_, i) => `M0 ${scale.y(start / rate + duration * i / steps)}H${WIDTH}`);
    divisions.setAttribute("d", marks.join(""));
    if (symbols) {
      const estimate = symbols / duration;
      // Allow one trace interval at each end. A shorter selection cannot support a bounded estimate.
      output.value = duration > 2 * resolution
        ? `Estimate: ${concise(estimate)} symbols/s (±${Math.ceil(symbols / (duration - 2 * resolution) - estimate)})`
        : "Too short to estimate at this resolution.";
    }
  }
  update();
  const axis = h("div", { class: "ms-axis" }, [0, 0.5, 1].map((f) => h("span", {}, `${Number(scale.hz(f * WIDTH).toFixed(1))} Hz`)));
  const element = h("div", { class: "ms-body" },
    h("div", {}, h("div", { class: "ms-labels small" }, "Waterfall", h("span", {}, "Frequency trace")),
      h("div", { class: "ms-plot" }, plot, wave, lines), axis,
      h("p", { class: "small quiet" }, `Time downwards from ${first} to ${first + samples} samples at ${rate} Hz. Drag the lines or use the arrow keys in the boxes.`)),
    h("div", {}, controls, selection, problem, h("p", { class: "small quiet" }, `Resolution: trace ${ms(resolution)}; waterfall ${ms(image.resolution_seconds)}, ${concise(image.resolution_hz)} Hz.`)));
  return { element, valid: () => !invalidInputs().length, colour };
}

import { cut } from "../core/cut.js";
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h, svg } from "../core/dom.js";
import { count, hz, mhz, seconds } from "../core/format.js";
import { anchor, badge, button, field, fieldErrors, note } from "../core/parts.js";
import { identityLabel, identityParts } from "../core/results.js";
import { openItem, rememberFilters } from "../core/router.js";
import { keep, settings as preferences } from "../core/settings.js";
import { singleKeysEnabled } from "../core/shortcuts.js";
import { full } from "../core/time.js";
import { spectrumSlice } from "../core/spectrum-slice.js";
import { inspection } from "../core/inspect.js";
import { HEIGHT, WIDTH, axes, fitView, painter, palettes, panView, rawPicture, tileReader, zoomView } from "../core/waterfall.js";

const title = "Signal workbench";
const kept = new WeakMap();
const CHECKS = { passed: "Passed", failed: "Failed", none: "No check" };
const NO_RAW = "Raw settings need a view wholly inside a clip with retained samples.";
const NO_STORE = "No clip storage is set up. Recorded items can still be explored.";
const SOURCE = { raw: "Raw samples", stored: "Stored spectrum", none: "No spectrum" };
const TOOLS = [["m", "Move"], ["z", "Zoom box"], ["r", "Reference"]];
const PAGE = 30;
const blank = () => ({ mode: "items", items: [] });
const labelOffset = (t, digits = t < 60 ? 3 : 1) => `${Number(t.toFixed(digits))} s`;
const precision = (span) => span < 1 ? Math.max(3, Math.ceil(-Math.log10(span)) + 1) : undefined;
function rangeText({ t0, t1, f0, f1 }) {
  const digits = precision(t1 - t0);
  return `${labelOffset(t0, digits)} to ${labelOffset(t1, digits)} · ${mhz(f0)} to ${mhz(f1)}`;
}

function linkedRange({ first, samples, low, high }, { seconds, rate, low_hz, high_hz }) {
  const band = {};
  if (low || high) {
    if (low?.length !== 1 || high?.length !== 1 || !first
        || !(low_hz <= +low[0] && +low[0] < +high[0] && +high[0] <= high_hz)) {
      throw new Error("Give a frequency range inside this recording.");
    }
    Object.assign(band, { f0: +low[0], f1: +high[0] });
  }
  if (first === undefined && samples === undefined) return null;
  // Match the decimal sample counts accepted by the clip endpoints. Never round a link to fit.
  const one = (values) => values?.length === 1 && /^\d{1,15}$/.test(values[0]);
  if (!one(first) || !one(samples) || Number(samples[0]) === 0) {
    throw new Error("Give one start sample and one positive sample count.");
  }
  const start = Number(first[0]), stop = start + Number(samples[0]);
  if (stop > Math.round(seconds * rate)) throw new Error("That sample range is outside this recording.");
  return { t0: start / rate, t1: stop / rate, ...band };
}

function pictureSettings(filters) {
  const settings = { palette: "Viridis", contrast: 1, average: 1, floor: -115, ceiling: -55,
    size: 512, overlap: 0.5, window: "hann", plane: "peak" };
  for (const key of Object.keys(settings)) {
    if (!filters[key]) continue;
    if (filters[key].length !== 1) throw new Error("Give each picture setting once.");
    settings[key] = typeof settings[key] === "string" ? filters[key][0] : Number(filters[key][0]);
  }
  const { palette, contrast, average, floor, ceiling } = settings;
  if (![64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536].includes(settings.size)
      || ![0, 0.25, 0.5, 0.75, 0.875].includes(settings.overlap)
      || !["hann", "hamming", "blackman", "rectangular"].includes(settings.window)
      || !["peak", "mean"].includes(settings.plane) || !palettes.includes(palette) || ![1, 3, 5, 9].includes(average)
      || !(contrast >= 0.4 && contrast <= 2.5 && Number.isInteger(contrast * 10))
      || !Number.isInteger(floor) || floor < -200 || floor > -80
      || !Number.isInteger(ceiling) || ceiling < -75 || ceiling > 20) throw new Error("Check the linked picture settings.");
  return settings;
}

function overlayFilters(filters) {
  const layers = { frames: "fold" };
  for (const key of ["type", "id", "check", "frames"]) {
    if (!filters[key]) continue;
    if (filters[key].length !== 1) throw new Error("Give each item filter once.");
    layers[key] = filters[key][0];
  }
  if ((layers.check && !Object.hasOwn(CHECKS, layers.check)) || !["fold", "hide", "show"].includes(layers.frames)) {
    throw new Error("Check the linked item filters.");
  }
  return layers;
}

function around(item) {
  const dt = Math.max(2, (item.seconds || 0) * 2), df = Math.max(5000, (item.bandwidth_hz || 0) * 2);
  const at = item.second + (item.seconds || 0) / 2;
  return { t0: at - dt, t1: at + dt, f0: item.freq_hz - df, f1: item.freq_hz + df };
}

function extent(clip, rate) {
  const half = Math.min(clip.usable_hz, clip.rate_hz) / 2;
  return { t0: clip.first / rate, t1: (clip.first + clip.samples) / rate, f0: clip.centre_hz - half, f1: clip.centre_hz + half };
}

const fits = (view, clip) => view.t0 >= clip.t0 - 1e-9 && view.t1 <= clip.t1 + 1e-9 && view.f0 >= clip.f0 && view.f1 <= clip.f1;
const overlaps = (a, b) => a.t0 < b.t1 && b.t0 < a.t1 && a.f0 < b.f1 && b.f0 < a.f1;
function showsItem(view, item) {
  const half = (item.bandwidth_hz || 0) / 2;
  return item.freq_hz + half >= view.f0 && item.freq_hz - half < view.f1 && item.second < view.t1
    && (item.second >= view.t0 || item.second + (item.seconds || 0) > view.t0);
}
const scope = ({ t0, t1, f0, f1 }) => ({ first: t0, stop: t1, low: f0, high: f1 });

function measureBand(area, clip, bounds) {
  // Measure uses whole-Hz cursor bounds. Prefer the integers inside the view,
  // or the nearest 1 Hz band when both edges round inward to the same integer.
  const min = Math.ceil(Math.max(clip.f0, bounds.f0)), max = Math.floor(Math.min(clip.f1, bounds.f1));
  if (min >= max) return null;
  const low = Math.max(min, Math.ceil(area.f0)), high = Math.min(max, Math.floor(area.f1));
  if (low < high) return { low, high };
  const left = Math.max(min, Math.min(max - 1, Math.round(area.f0 + (area.f1 - area.f0 - 1) / 2)));
  return { low: left, high: left + 1 };
}

function samples({ t0, t1, f0, f1 }, rate) {
  const first = Math.round(t0 * rate);
  return { first, samples: Math.max(1, Math.round(t1 * rate) - first), frequency: Math.round((f0 + f1) / 2) };
}

function label(item) {
  if (item.unconfirmed) return item.total ? `${item.total} unconfirmed sensor reports` : "Unconfirmed sensor report";
  const kind = item.kind === "frame" ? "control" : item.kind;
  if (kind === "signal" && /\bsignal$/i.test(item.title)) return item.title;
  return item.total ? `${item.total} ${item.title} control frames` : `${item.title} ${kind}`;
}

function marksFor(items, view, fold) {
  const { x, y } = axes(view);
  const groups = new Map(), marks = [];
  for (const item of items) {
    const left = x(item.freq_hz - (item.bandwidth_hz || 0) / 2);
    const width = Math.max(item.seconds ? 2 : 8, x(item.freq_hz + (item.bandwidth_hz || 0) / 2) - left);
    const top = y(item.second), height = item.seconds ? Math.max(2, y(item.second + item.seconds) - top) : 0;
    const mark = { ...item, x: left - (item.bandwidth_hz ? 0 : width / 2), y: top, width, height };
    if (!fold || item.kind !== "frame") marks.push(mark);
    else {
      // This is a display group, not a claim that the decoder read identical payloads.
      const bin = JSON.stringify([Math.floor(top / 20), item.freq_hz, item.type, item.checked, item.unconfirmed, item.identities]);
      if (!groups.has(bin)) groups.set(bin, []);
      groups.get(bin).push(mark);
    }
  }
  for (const some of groups.values()) {
    const [first] = some;
    marks.push(some.length === 1 ? first : { ...first, height: 0, total: some.length, members: some });
  }
  return marks.sort((a, b) => a.second - b.second);
}

function density({ cells, rows, columns }) {
  const w = WIDTH / columns, h = HEIGHT / rows;
  const deepest = Math.max(1, ...cells.map((one) => one[2]));
  const bins = Array.from({ length: 9 }, () => []);
  for (const [x, y, n] of cells) {
    const i = Math.round(8 * Math.log1p(n) / Math.log1p(deepest));
    bins[i].push(`M${x * w} ${y * h}h${w}v${h}h${-w}Z`);
  }
  return bins.map((pieces, i) => pieces.length && svg("path", {
    d: pieces.join(""), class: "wb-density", "fill-opacity": 0.18 + 0.055 * i,
  })).filter(Boolean);
}

function markShape(one, key) {
  const cls = `wb-mark wb-${one.checked}${key === one.key ? " wb-focus" : ""}`;
  const { x, y, width, height } = one;
  const body = height ? svg("rect", { x, y, width, height, class: cls })
    : svg("path", { d: `M${x} ${y}h${width}m${-width / 2} 0v-5`, class: cls });
  return one.total ? svg("g", {}, body, svg("text", { x: x + width + 3, y: y + 4, class: "wb-fold" }, `×${one.total}`)) : body;
}

function region(area, view, cls) {
  const { x, y } = axes(view);
  const left = x(area.f0), top = y(area.t0);
  return svg("rect", { x: left, y: top, width: x(area.f1) - left, height: y(area.t1) - top, class: cls });
}

function coordinates(event, element) {
  const { left, top, width, height } = element.getBoundingClientRect();
  return [Math.max(0, Math.min(WIDTH, (event.clientX - left) / width * WIDTH)),
    Math.max(0, Math.min(HEIGHT, (event.clientY - top) / height * HEIGHT))];
}

function ticks(make) {
  return Array.from({ length: 5 }, (_, i) => make(i / 4));
}

/** Width of the local peak at the cursor time, without bridging missing bins or view edges. */
function thresholdWidths(pieces, area, frequency, time) {
  const rows = [];
  for (const { about: a, bytes } of pieces) {
    const row = Math.round((time - a.first_row_second) / a.row_seconds);
    if (row < 0 || row >= a.rows) continue;
    const first = Math.max(0, Math.ceil((area.f0 - a.low_hz) / a.bin_hz));
    const last = Math.min(a.columns - 1, Math.floor((area.f1 - a.low_hz) / a.bin_hz));
    if (first <= last) rows.push({ a, bytes, row, first, last });
  }
  const step = rows[0]?.a.bin_hz;
  if (!step) return [null, null];
  const origin = rows[0].a.low_hz;
  const spans = rows.map(({ a, ...row }) => ({ ...row, a, offset: Math.round((a.low_hz - origin) / step) }));
  const level = (bin) => {
    for (const { a, bytes, row, first, last, offset } of spans) {
      const column = bin - offset;
      if (column >= first && column <= last) return a.level_low + bytes[row * a.columns + column] * a.level_step;
    }
    return -Infinity;
  };
  let peak = Math.round((frequency - origin) / step), top = level(peak);
  if (!Number.isFinite(top)) return [null, null];
  const direction = level(peak + 1) > level(peak - 1) ? 1 : -1;
  for (let next; (next = level(peak + direction)) > top;) { peak += direction; top = next; }
  function edge(threshold, side) {
    let bin = peak, inside = top, outside = level(bin + side);
    while (outside > threshold) { bin += side; inside = outside; outside = level(bin + side); }
    if (!Number.isFinite(outside)) return null;
    return bin + side * (inside - threshold) / (inside - outside);
  }
  return [3, 20].map((drop) => {
    const left = edge(top - drop, -1), right = edge(top - drop, 1);
    return left === null || right === null ? null : (right - left) * step;
  });
}

async function snapshot(canvas, overlay, background) {
  const out = h("canvas", { width: canvas.width, height: canvas.height });
  const draw = out.getContext("2d");
  draw.fillStyle = background;
  draw.fillRect(0, 0, out.width, out.height);
  draw.drawImage(canvas, 0, 0);
  const copy = overlay.cloneNode(true);
  copy.setAttribute("width", out.width);
  copy.setAttribute("height", out.height);
  const originals = overlay.querySelectorAll("*");
  copy.querySelectorAll("*").forEach((node, i) => {
    const style = getComputedStyle(originals[i]);
    for (const name of ["fill", "stroke", "stroke-width", "stroke-dasharray", "paint-order", "vector-effect", "font-size", "font-family"]) {
      node.setAttribute(name, style.getPropertyValue(name));
    }
  });
  // The viewer's image policy allows data URLs, not blob URLs. The SVG contains only plot marks.
  const image = new Image();
  image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(new XMLSerializer().serializeToString(copy))}`;
  await image.decode();
  draw.drawImage(image, 0, 0, out.width, out.height);
  return new Promise((resolve) => out.toBlob(resolve, "image/png"));
}

const SERIES = ["Noise", "Mean", "Peak"];
const channelKey = ({ freq_hz, width_hz }) => `${freq_hz}:${width_hz}`;

function levelPlot() {
  const size = 600, height = 100;
  const plot = svg("svg", { viewBox: `0 0 ${size} ${height}`, role: "img", "aria-label": "Channel noise, mean and peak over time" });
  const selection = svg("rect", { class: "wb-level-selection", height });
  const fieldWrap = field("Channel", { options: [], on: { change: () => draw() } });
  const select = fieldWrap.querySelector("select");
  const slider = h("input", { type: "range", min: 0, value: 0, "aria-label": "Measured window", on: { input: read } });
  const reading = h("output", { "aria-live": "polite" });
  const scale = h("div", { class: "wb-level-scale small" });
  const summary = h("p", { class: "quiet small" });
  const body = h("div", {}, fieldWrap, plot, scale, h("label", {}, "Measured window ", slider), reading);
  const node = h("section", { class: "wb-levels", hidden: true, "aria-label": "Channel levels" },
    h("h3", {}, "Channel levels"), summary, body);
  let channels = [], area, more, chosen, points, x;

  function read() {
    const { first_s, last_s, values } = points[slider.valueAsNumber];
    selection.setAttribute("x", x(first_s));
    selection.setAttribute("width", x(last_s) - x(first_s));
    const valuesText = values.map((v, i) => `${SERIES[i]} ${v === null ? "unknown" : `${v.toFixed(1)} dBFS`}`);
    reading.value = [`${labelOffset(first_s)} to ${labelOffset(last_s)}`, ...valuesText].join(" · ");
    slider.setAttribute("aria-valuetext", reading.value);
  }

  function draw() {
    const channel = channels.find((one) => channelKey(one) === select.value);
    chosen = select.value;
    points = channel.points.map((p) => {
      const noise = p.noise === null ? null : 10 * Math.log10(p.noise);
      const values = [noise, ...[p.mean, p.peak].map((v) => noise === null || v === null ? null : noise + v)];
      return { ...p, values };
    });
    const values = points.flatMap((p) => p.values).filter(Number.isFinite);
    const min = values.length ? Math.floor(Math.min(...values)) - 1 : -1;
    const max = values.length ? Math.ceil(Math.max(...values)) + 1 : 1;
    const y = (v) => height * (max - v) / (max - min);
    x = (t) => size * Math.max(0, Math.min(1, (t - area.t0) / (area.t1 - area.t0)));
    plot.replaceChildren(selection, ...SERIES.map((name, i) => svg("path", { class: `wb-level-${name.toLowerCase()}`,
      d: points.map(({ first_s, last_s, values }) => values[i] === null ? "" : `M${x(first_s)} ${y(values[i])}H${x(last_s)}`).join("") })));
    scale.replaceChildren(h("span", {}, labelOffset(area.t0)), h("span", {}, `${min} to ${max} dBFS`), h("span", {}, labelOffset(area.t1)));
    summary.textContent = `Noise (dotted), mean (dashed), peak (solid). ${points.length} of ${count(channel.total)} measured windows shown.${more ? " Zoom in for other channels." : ""}`;
    slider.max = points.length - 1;
    slider.value = 0;
    read();
  }

  return { node, show(data, at, error) {
    channels = data?.channels || [];
    area = at;
    more = data?.more;
    node.hidden = !channels.length && !error;
    body.hidden = !channels.length;
    if (!channels.length) { summary.textContent = error || ""; return; }
    select.replaceChildren(...channels.map((one) => h("option", { value: channelKey(one) }, `${mhz(one.freq_hz)} · ${hz(one.width_hz)}`)));
    if (channels.some((one) => channelKey(one) === chosen)) select.value = chosen;
    draw();
  } };
}

function build(view, ctx, source) {
  const { item, rate, start, recording } = source;
  const path = `/recordings/${encodeURIComponent(recording)}`;
  const itemPath = item && `/items/${encodeURIComponent(item.key)}`;
  const bounds = { t0: 0, t1: source.seconds, f0: source.low_hz, f1: source.high_hz };
  const range = linkedRange(ctx.filters, source);
  const linkedClip = ctx.filters.clip?.[0], frequency = Number(ctx.filters.frequency?.[0]);
  if (linkedClip && (!range || ctx.filters.clip.length !== 1 || !/^[0-9a-f]{32}$/.test(linkedClip)
      || (ctx.filters.frequency && (ctx.filters.frequency.length !== 1 || !Number.isSafeInteger(frequency) || frequency <= 0)))) {
    throw new Error("Check the linked raw clip.");
  }
  const startView = { ...(item ? fitView(around(item), bounds) : bounds), ...range };
  let area = startView, shown = blank(), marks = [], settingClip;
  let previousHits = "", dismissedHits = "", hoverTimer;
  let visibleBands = [], withheld = [];
  let layers = overlayFilters(ctx.filters), settings = pictureSettings(ctx.filters);
  let active, flight, timer, readTiles, metadata, metadataWork, mediaError = "", drag;
  let anchorClips = [], clipInfo, clipWork;
  const types = new Map(), people = new Set(layers.id ? [layers.id] : []);
  const canvas = h("canvas", { width: WIDTH, height: HEIGHT, "aria-hidden": "true" });
  const svgPlot = svg("svg", { viewBox: `0 0 ${WIDTH} ${HEIGHT}`, preserveAspectRatio: "none", "aria-hidden": "true" });
  const picture = painter(canvas);
  const slice = spectrumSlice(start);
  const bitmap = h("canvas", { width: canvas.width, height: canvas.height });
  const saved = bitmap.getContext("2d"), display = canvas.getContext("2d");
  display.imageSmoothingEnabled = false;
  let pieces = [], painted;

  const scaleF = h("div", { class: "wb-frequency", "aria-hidden": "true" });
  const scaleT = h("div", { class: "wb-time", "aria-hidden": "true" });
  const windowText = h("p", { class: "quiet small wb-window", "aria-live": "polite" });
  const spectrumState = h("span", { class: "badge", role: "status" }, SOURCE.none);
  const message = h("p", { class: "quiet small wb-media" });
  const overlayState = h("p", { class: "quiet small", role: "status" });
  const hover = h("div", { class: "wb-hover small" });
  const bandBody = h("div", { class: "wb-table" });
  const bandList = h("details", { class: "wb-bands", hidden: true, open: true }, h("summary", {}, "UK band plan in this view"), bandBody);
  const picked = h("div", { class: "wb-picked" });
  const list = h("div", { class: "wb-table" });
  const widths = h("p", { class: "wb-widths small", hidden: true });
  const help = h("p", { id: "wb-keys", class: "quiet small" }, "Drag to move or choose Zoom box. With Reference, click then move to compare times, harmonics and sidebands and read widths around the cursor’s local peak. Or press Space to pin, then use arrows. Scroll to pan; Shift + scroll to zoom. On the plot: arrows to pan, + or − to zoom, Enter for visible items, M for Move, Z for Zoom box, R for Reference and A for Auto-range.");
  const plot = h("div", { class: "wb-plot", tabindex: "0", role: "group", "aria-label": "Waterfall", "aria-describedby": help.id }, canvas, svgPlot);
  const rawButton = button("Open raw clip", () => {
    const one = clipInfo?.areas.find((one) => !one.silent);
    if (one) move(one.area);
  }, { cls: "small" });
  rawButton.hidden = true;
  const measure = anchor("Measure this range", "", { cls: "btn small" });
  measure.hidden = true;

  function control(label, options, value, apply, extra) {
    return field(label, { options, value, "aria-label": label,
      on: { change: (event) => apply(event.target.value) }, ...extra });
  }

  function adjust(name, input, redraw = true) {
    settings = { ...settings, [name]: Number(input.value) };
    const out = input.parentElement.querySelector("output");
    out.value = `${input.value}${name === "contrast" ? "" : " dB"}`;
    if (redraw) colour();
  }

  function slider(label, name, min, max, step) {
    const output = h("output", {}, `${settings[name]}${name === "contrast" ? "" : " dB"}`);
    return h("label", { class: "fld" }, h("span", {}, label, " ", output), h("input", {
      type: "range", min, max, step, value: settings[name], "aria-label": label,
      on: { input: (event) => adjust(name, event.target), change: () => remember() },
    }));
  }

  const avg = control("Averaging", [[1, "1 transform"], [3, "3 transforms"], [5, "5 transforms"], [9, "9 transforms"]], settings.average,
    (n) => { settings = { ...settings, average: Number(n) }; remember(); update(false); }, { "aria-describedby": "wb-raw-reason", disabled: true });
  const rawReason = h("p", { id: "wb-raw-reason", class: "quiet small" }, NO_RAW);
  // A linked type must still be visible when no item matches all the filters.
  if (layers.type) types.set(layers.type, layers.type);
  const type = control("Type", [["", "All types"], ...types], layers.type, (type) => filter({ type }));
  const who = field("Identity", { name: "id", value: layers.id ? identityLabel(layers.id) : "", list: "wb-identities",
    "aria-label": "Identity", "aria-describedby": "wb-identity-tip",
    hint: h("span", { id: "wb-identity-tip" }, "Zoom in for identities in visible items."), placeholder: "Identity name or number" });
  const identityInput = who.querySelector("input");
  const identities = h("datalist", { id: "wb-identities" });
  const identityProblem = h("p", { class: "quiet small", role: "status" });
  const errors = fieldErrors(identityProblem);
  identityInput.addEventListener("input", errors.edited);
  const entityFilter = h("form", { class: "wb-controls wb-identity", on: { submit(event) {
    event.preventDefault();
    const text = identityInput.value.trim(), typed = text.toLowerCase();
    const matches = [...people].filter((id) => identityLabel(id).toLowerCase() === typed || identityParts(id)?.value.toLowerCase() === typed);
    const id = !text || identityParts(text) ? text : matches.length === 1 ? matches[0] : null;
    if (id === null) return errors.show("Choose an identity from the suggestions, or clear the field for all identities.", identityInput);
    errors.clear();
    if (id) people.add(id);
    identityInput.value = id ? identityLabel(id) : "";
    if ((layers.id || "") !== id) filter({ id });
  } } }, who, identities, h("button", { class: "btn small", type: "submit" }, "Apply identity"), identityProblem);
  const tools = h("div", { class: "seg", role: "group", "aria-label": "Pointer tool" });
  let tool = "Move", zoomAxis = "Both", uk = false;
  let cursor = [WIDTH / 2, HEIGHT / 2];
  function zoom(factor, ...point) {
    const next = zoomView(area, factor, ...point);
    if (zoomAxis === "Frequency") Object.assign(next, { t0: area.t0, t1: area.t1 });
    if (zoomAxis === "Time") Object.assign(next, { f0: area.f0, f1: area.f1 });
    move(next);
  }
  function pickTool(name) {
    tool = name;
    cursor = [WIDTH / 2, HEIGHT / 2];
    slice.reset();
    widths.hidden = true;
    for (const node of tools.children) node.setAttribute("aria-pressed", String(node.textContent === name));
  }
  for (const [key, name] of TOOLS) {
    const select = button(name, () => pickTool(name), { pressed: name === tool });
    select.setAttribute("aria-keyshortcuts", key.toUpperCase());
    tools.append(select);
  }

  function transform(label, key, choices) {
    return control(label, choices.map((v) => [v, String(v)]), settings[key], (value) => {
      settings[key] = typeof settings[key] === "number" ? Number(value) : value;
      remember();
      update(false);
    });
  }
  const stft = h("fieldset", { class: "wb-controls", disabled: true }, h("legend", {}, "Raw transforms"),
    transform("FFT size", "size", [64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536]),
    transform("Overlap", "overlap", [0, 0.25, 0.5, 0.75, 0.875]),
    transform("Window", "window", ["hann", "hamming", "blackman", "rectangular"]));
  const dark = slider("Darkest", "floor", -200, -80, 1), bright = slider("Brightest", "ceiling", -75, 20, 1);
  const auto = button("Auto-range", () => {
    let min = Infinity, max = -Infinity;
    for (const { about, bytes } of pieces) for (const n of bytes) {
      const level = about.level_low + n * about.level_step;
      min = Math.min(min, level);
      max = Math.max(max, level);
    }
    if (!Number.isFinite(min)) return;
    for (const [wrap, key, value] of [[dark, "floor", Math.floor(min)], [bright, "ceiling", Math.ceil(max)]]) {
      const input = wrap.querySelector("input");
      input.value = value;
      adjust(key, input, false);
    }
    colour();
    remember();
  });
  auto.setAttribute("aria-keyshortcuts", "A");
  const exportStatus = h("span", { class: "quiet small", role: "status" });
  const exportPng = button("Download waterfall PNG", async () => {
    try {
      const blob = await snapshot(canvas, svgPlot, getComputedStyle(plot).backgroundColor);
      if (!blob) throw new Error("No PNG was produced.");
      if (ctx.signal.aborted) return;
      const href = URL.createObjectURL(blob);
      h("a", { href, download: "waterfall.png" }).click();
      setTimeout(() => URL.revokeObjectURL(href), 10000);
      exportStatus.textContent = "Waterfall PNG downloaded.";
    } catch {
      exportStatus.textContent = "Could not make a PNG of this waterfall.";
    }
  }, { cls: "small", icon: "down", disabled: true });
  const gaps = h("div", { class: "small" }), lab = h("div");
  const withheldNote = h("p", { class: "quiet small wb-withheld-key", hidden: true });
  const levels = levelPlot();
  view.replaceChildren(...ctx.head(item ? `${label(item)} · ${mhz(item.freq_hz)} · ${full(start)}` : `Recording from ${full(start)}`,
    anchor("Recording details", link("recordings", { filters: { recording } }), { cls: "btn small" })),
  h("div", { class: "wb-toolbar acts" }, tools,
    anchor("Tune live", link("live", { filters: { hz: item?.freq_hz ?? Math.round((startView.f0 + startView.f1) / 2) } }), { cls: "btn small" }),
    h("div", { class: "seg", role: "group", "aria-label": "Zoom" },
      button("+", () => zoom(0.5), { aria: "Zoom in" }),
      button("−", () => zoom(2), { aria: "Zoom out" }),
      button("Everything", () => move(bounds))),
    control("Zoom axis", [["Both", "Both"], ["Frequency", "Frequency"], ["Time", "Time"]], zoomAxis, (value) => { zoomAxis = value; }),
    h("label", {}, h("input", { type: "checkbox", on: { change: (e) => { uk = e.target.checked; updateBands(); paintMarks(); } } }), " UK band plan"),
    (item || range) && button(range ? "Back to the linked range" : "Back to the item", () => move(startView)), rawButton, measure),
  h("details", { class: "card wb-settings", open: preferences.workbenchPictureOpen === true,
    on: { toggle: ({ currentTarget }) => keep({ workbenchPictureOpen: currentTarget.open }) } }, h("summary", {}, "Picture settings"),
    h("div", { class: "wb-controls" },
      control("Colours", palettes.map((name) => [name, name]), settings.palette, (palette) => { settings = { ...settings, palette }; colour(); remember(); }),
      slider("Contrast", "contrast", 0.4, 2.5, 0.1), dark, bright, auto, avg,
      transform("Stored plane", "plane", ["peak", "mean"])), stft, rawReason),
  h("section", { class: "card wb-pane", "aria-label": "Signal picture" },
    h("div", { class: "wb-head" }, windowText, spectrumState),
    h("div", { class: "wb-chart" }, scaleT, plot, scaleF, hover, h("div", {}, slice.element, widths)), gaps,
    h("div", { class: "wb-legend small" }, h("span", {}, "Frequency (MHz) · time from recording start (s)"),
      h("span", { class: "wb-raw-key" }, "Raw clip outline"), h("span", { class: "wb-density-key" }, "Item density")),
    withheldNote, levels.node, bandList, message, help, h("div", { class: "acts" }, exportPng, exportStatus),
    source.storage && rate && cut("Download visible range (SigMF tar)", recording, item?.key, () => ({
      ...samples(area, rate), low: Math.ceil(area.f0), high: Math.floor(area.f1),
      clip: area === startView && linkedClip ? linkedClip : settingClip?.id,
    }), ctx.signal), picked, lab),
  h("section", { class: "card wb-items", "aria-label": "Recorded items" }, h("h2", {}, "Recorded items"),
    h("div", { class: "wb-controls" }, type,
      control("Check", [["", "All checks"], ...Object.entries(CHECKS)], layers.check, (check) => filter({ check })),
      control("Control frames", [["fold", "Fold repeats"], ["show", "Show all"], ["hide", "Hide"]], layers.frames, (frames) => filter({ frames }))),
    entityFilter, overlayState, list));

  function colour() {
    picture(null);
    slice.draw(area, pieces, settings);
    auto.disabled = exportPng.disabled = !pieces.length;
    if (pieces.length) {
      for (const tile of pieces) picture(tile, area, settings);
      saved.clearRect(0, 0, bitmap.width, bitmap.height);
      saved.drawImage(canvas, 0, 0);
      painted = area;
    } else if (painted && overlaps(area, painted)) {
      // Use the last finished bitmap, not a copy of the last drag frame.
      const { x, y } = axes(area);
      display.drawImage(bitmap, x(painted.f0), y(painted.t0),
        x(painted.f1) - x(painted.f0), y(painted.t1) - y(painted.t0));
    }
  }

  function showPicture(tiles = []) {
    widths.hidden = true;
    pieces = tiles;
    painted = null;
    colour();
  }

  function updateBands() {
    bandList.hidden = !uk;
    if (!uk) {
      visibleBands = [];
      bandBody.replaceChildren();
      return;
    }
    const next = (source.uk_bands || []).filter((band) => band.low_hz < area.f1 && band.high_hz > area.f0);
    if (bandBody.hasChildNodes() && next.length === visibleBands.length && next.every((band, index) => band === visibleBands[index])) return;
    visibleBands = next;
    bandBody.replaceChildren(next.length ? h("table", { "aria-label": "UK band plan" },
      h("thead", {}, h("tr", {}, ["Band", "Frequency range"].map((text) => h("th", { scope: "col" }, text)))),
      h("tbody", {}, next.map((band) => h("tr", {}, h("th", { scope: "row" }, band.name),
        h("td", {}, `${mhz(band.low_hz)} to ${mhz(band.high_hz)}`)))))
      : h("p", {}, "No UK band plan entries in this frequency range."));
  }

  function paintMarks() {
    const known = clipInfo?.areas || [];
    const nodes = withheld.map((one) => region({
      t0: Math.max(area.t0, one.first / rate), t1: Math.min(area.t1, one.stop / rate),
      f0: Math.max(area.f0, one.freq_hz - one.width_hz / 2), f1: Math.min(area.f1, one.freq_hz + one.width_hz / 2),
    }, area, "wb-withheld"));
    nodes.push(...(shown.mode === "density" ? density(shown) : marks.map((one) => markShape(one, item?.key))));
    nodes.push(...known.map((one) => region(one.area, area, "wb-raw-edge")));
    if (drag?.box) {
      const [x, y] = drag.point, [xx, yy] = drag.to;
      nodes.push(svg("rect", { x: Math.min(x, xx), y: Math.min(y, yy), width: Math.abs(x - xx), height: Math.abs(y - yy), class: "wb-zoom-box" }));
    }
    const scale = axes(area);
    for (const band of visibleBands) {
      const left = Math.max(0, scale.x(band.low_hz)), right = Math.min(WIDTH, scale.x(band.high_hz));
      nodes.push(svg("rect", { x: left, width: right - left, height: 24, fill: "#192239", stroke: "white" }),
        svg("text", { x: left + 4, y: 17, fill: "white" }, band.name));
    }
    const lost = (metadata?.gaps || []).filter(({ second }) => second >= area.t0 && second < area.t1);
    gaps.textContent = lost.length ? `${lost.length} gaps · ${lost.reduce((n, g) => n + g.samples, 0)} samples missing` : "";
    for (const { second } of lost) nodes.push(svg("path", { stroke: "#ff8877", "stroke-dasharray": "8 4", d: `M0 ${scale.y(second)}H${WIDTH}` }));
    svgPlot.replaceChildren(...nodes, slice.reference, slice.pointer);
  }

  function remember(initial = false, ready = !measure.hidden) {
    const one = settingClip;
    const { first, samples: length } = samples(area, rate);
    const filters = { recording, key: !one || one.path === itemPath || one.filters.guard ? item?.key : undefined,
      first, samples: length, clip: one?.id, frequency: one?.filters.frequency, ...settings, ...layers };
    if (!initial) rememberFilters(ctx, { ...filters, low: area.f0, high: area.f1 });
    if (one && ready) {
      const band = measureBand(area, one.area, bounds);
      measure.hidden = !band;
      if (band) measure.href = link("measure", { filters: { ...filters, ...band } });
    }
  }

  function setRaw(one, reason) {
    settingClip = one;
    if (one) remember(area === startView && !linkedClip, true);
    else measure.hidden = true;
    stft.disabled = !one;
    avg.querySelector("select").disabled = !one;
    rawReason.textContent = one ? "Averaging combines successive transforms of the raw samples." : reason || NO_RAW;
  }

  function renderClip(info) {
    clipInfo = info;
    const offer = info.areas.find((one) => !one.silent)?.area;
    rawButton.hidden = !offer || fits(area, offer);
    paintMarks();
  }

  function regions(found, clipPath, filters) {
    // The clip endpoint, not the overlay, decides what samples could be shown.
    const areas = found.clips.filter((one) => one.state === "available").map((one) => ({
      retained: one, id: one.clip, area: extent(one, rate), rate: one.rate_hz, silent: one.partly_silent, path: clipPath,
      filters: filters || { frequency: one.centre_hz },
    }));
    const why = found.why[0]?.message || (found.complete === false ? "Zoom in to check more raw clip areas."
      : !areas.length && "No retained raw clip was found in this view.");
    return { areas, why };
  }

  function table() {
    marks = marksFor(shown.items || [], area, layers.frames === "fold");
    paintMarks();
    if (shown.mode === "density") {
      const total = count(shown.cells.reduce((sum, cell) => sum + cell[2], 0));
      overlayState.textContent = shown.cells.length ? `${total} item starts in this view. Zoom in for individual items.` : "No items in this view.";
      list.replaceChildren();
      return;
    }
    overlayState.textContent = marks.length ? `${count(marks.length)} visible ${marks.length === 1 ? "mark" : "marks"}${marks.some((one) => one.total) ? ", including folded control frames" : ""}.` : "No items in this view.";
    const headers = ["Item", "Time from start", "Frequency", "Length", "Check", "Identities"];
    const rows = marks.map((one) => h("tr", {},
      h("th", { scope: "row" }, choose(one)), h("td", {}, labelOffset(one.second)), h("td", {}, mhz(one.freq_hz)),
      h("td", {}, one.total ? "Folded" : one.seconds ? labelOffset(one.seconds) : "Start only"), h("td", {}, one.unconfirmed ? "Unconfirmed" : CHECKS[one.checked]),
      h("td", {}, one.identities.map((id) => anchor(identityLabel(id), link("identity", { filters: { id } }), { cls: "" })))));
    list.replaceChildren(...(marks.length ? [h("table", { "aria-label": "Visible items" },
      h("thead", {}, h("tr", {}, headers.map((text) => h("th", { scope: "col" }, text)))), h("tbody", {}, rows))] : []));
  }

  function choices(label, items) {
    picked.replaceChildren(...(items.length ? [h("h3", {}, label),
      h("ul", { class: "plain", "aria-label": label }, items.map((one) => h("li", {}, choose(one))))] : []));
  }

  function choose(one) {
    return button(label(one), () => {
      if (one.members) {
        choices("Folded control frames", one.members);
        picked.querySelector("button")?.focus();
      } else openItem({ key: one.key, rec: recording });
    }, { cls: "link", aria: `${label(one)} at ${labelOffset(one.second)}` });
  }

  function hit(x, y) {
    return marks.filter((one) => x >= one.x - 6 && x <= one.x + one.width + 6 && y >= one.y - 7 && y <= one.y + one.height + 6);
  }

  function cancelHoverHide() {
    clearTimeout(hoverTimer);
    hoverTimer = undefined;
  }

  function clearHover() {
    cancelHoverHide();
    previousHits = "";
    hover.replaceChildren();
  }

  function hideHoverSoon() {
    if (previousHits && hoverTimer === undefined) hoverTimer = setTimeout(clearHover, 500);
  }

  function clearPick() {
    dismissedHits = "";
    clearHover();
    picked.replaceChildren();
  }

  function filter(changes) {
    layers = { ...layers, ...changes };
    rememberFilters(ctx, { ...ctx.filters, ...layers });
    remember(true);
    // Layer changes have no effect on spectrum bytes or raw settings.
    update(true);
  }

  async function overlays(at, signal) {
    overlayState.textContent = "Loading visible items…";
    try {
      const mode = at.t1 - at.t0 >= bounds.t1 * 0.75 ? "density" : "items";
      const result = await get(`${path}/overlay`, { ...scope(at), ...layers, mode }, signal);
      if (signal.aborted) return;
      shown = result;
      for (const [key, name] of shown.types || []) if (types.size < 128) types.set(key, name);
      for (const one of shown.items || []) {
        if (one.type && types.size < 128) types.set(one.type, one.title);
        for (const id of one.identities) if (people.size < 128) people.add(id);
      }
      const select = type.querySelector("select");
      select.replaceChildren(h("option", { value: "" }, "All types"), ...[...types].sort((a, b) => a[1].localeCompare(b[1]))
        .map(([value, text]) => h("option", { value }, text)));
      select.value = layers.type || "";
      const labels = [...new Set([...people].map(identityLabel))].sort((a, b) => a.localeCompare(b));
      identities.replaceChildren(...labels.map((value) => h("option", { value })));
      table();
    } catch (error) {
      if (!signal.aborted) overlayState.textContent = error.message;
    }
  }

  async function clipsForView(at, signal) {
    if (linkedClip && frequency && at === startView) {
      const { first, samples: length } = samples(at, rate);
      const filters = { frequency, guard: item?.key };
      const found = await get(`${path}/clips`, { ...filters, first, samples: length }, signal);
      return regions(found, path, filters);
    }
    // Use the item's policy around its burst, at the linked range, and in clips it offered.
    // Only a viewport that has moved away can look for different clips as a recording view.
    if (itemPath && (at === startView || showsItem(at, item) || (range && overlaps(at, startView))
        || anchorClips.some((one) => fits(at, one.area)))) {
      if (!clipWork) {
        const lifetime = active.signal;
        clipWork = get(`${itemPath}/clips`, { recording }, lifetime).then((found) => {
          const info = regions(found, itemPath, { recording });
          if (!lifetime.aborted) anchorClips = info.areas;
          return info;
        }).catch((error) => ({ areas: [], why: error.message }));
      }
      return clipWork;
    }
    const { first, samples: length } = samples(at, rate);
    try {
      const found = await get(`${path}/clip-areas`, { first, samples: length, low: at.f0, high: at.f1 }, signal);
      return regions(found, path);
    } catch (error) {
      return { areas: [], why: error.message };
    }
  }

  function unavailable(reason, signal) {
    message.textContent = reason === rawReason.textContent ? "" : reason;
    if (!rawButton.hidden) {
      message.append(" Use Open raw clip to see the retained samples.");
      return;
    }
    const feedback = h("span", { role: "status" });
    const find = button("Find another spectrum", async () => {
      find.disabled = true;
      feedback.textContent = "Checking retained spectra…";
      try {
        let after;
        do {
          const page = await get("/recordings", { has_spectrum: 1, limit: PAGE, after }, signal);
          after = page.after;
          for (const row of page.recordings) {
            if (row.recording === recording || !hasBounds(row)) continue;
            try {
              await get(`/recordings/${row.recording}/spectrum`, {}, signal);
            } catch (error) {
              // The catalogue may still say available after a file goes missing.
              if (signal.aborted || error.retry || !([404, 409, 422].includes(error.status) || error.code === "bad_format")) throw error;
              continue;
            }
            if (!signal.aborted) ctx.go(link("workbench", { filters: { recording: row.recording } }));
            return;
          }
        } while (after && !signal.aborted);
        if (!signal.aborted) feedback.textContent = "No other retained spectrum could be opened.";
      } catch (error) {
        if (!signal.aborted) feedback.textContent = error.message;
      } finally { find.disabled = false; }
    }, { cls: "small" });
    message.append(" ", find, " ", anchor("Choose a recording", link("workbench"), { cls: "link" }), " ", feedback);
  }

  async function measurementBands(at, signal) {
    try {
      const { ranges, more } = await get(`${path}/metadata-ranges`, scope(at), signal);
      if (signal.aborted) return;
      withheld = ranges;
      withheldNote.hidden = !ranges.length;
      withheldNote.textContent = `${count(ranges.length)} metadata-only ${ranges.length === 1 ? "range" : "ranges"} shaded; contents withheld.${more ? " Zoom in to see more." : ""}`;
      paintMarks();
    } catch (error) {
      if (!signal.aborted) {
        withheldNote.hidden = false;
        withheldNote.textContent = `Could not check metadata-only ranges. ${error.message}`;
      }
    }
  }

  async function channelLevels(at, signal) {
    try {
      const data = await get(`${path}/channel-levels`, scope(at), signal);
      if (!signal.aborted) levels.show(data, at);
    } catch (error) {
      if (!signal.aborted) levels.show(null, at, error.message);
    }
  }

  async function spectrum(at, signal) {
    if (!source.storage) return channelLevels(at, signal);
    try {
      if (!metadataWork) {
        const lifetime = active.signal;
        metadataWork = get(`${path}/spectrum`, undefined, lifetime).then((found) => {
          if (lifetime.aborted) return;
          metadata = found;
          paintMarks();
          readTiles = tileReader(`${path}/spectrum`, found);
          mediaError = "";
        }).catch((error) => {
          if (!lifetime.aborted) mediaError = error.code === "bad_format"
            ? "The stored spectrum has an incompatible file format." : error.message;
        });
      }
      const info = { ...await clipsForView(at, signal) };
      if (signal.aborted) return;
      renderClip(info);
      const clip = info.areas.find((one) => !one.silent && fits(at, one.area)
        && (at !== startView || !linkedClip || one.id === linkedClip));
      if (at === startView && linkedClip && !clip && !info.why) info.why = "The linked raw clip no longer covers this view.";
      if (clip) {
        const { low, high } = scope(at);
        const inside = samples(at, rate);
        const { size, overlap, window } = settings;
        // Keep the user's requested averaging unless the tile budget needs more.
        const rows = Math.min(1024, Math.floor(2097152 / size));
        const average = Math.max(settings.average, Math.ceil((at.t1 - at.t0) * clip.rate / (size * (1 - overlap) * rows)));
        const params = { ...clip.filters, first: inside.first, samples: inside.samples, clip: clip.id, low, high, average, size, overlap, window, level_low: -200, level_high: 20 };
        try {
          const redrawn = await get(`${clip.path}/redraw`, params, signal);
          if (signal.aborted) return;
          if (redrawn.source === "raw" && redrawn.whole) {
            showPicture([rawPicture(redrawn)]);
            spectrumState.textContent = SOURCE.raw;
            message.textContent = "This view is drawn from raw samples, not the stored spectrum.";
            setRaw(clip);
            const band = measureBand(at, clip.area, bounds);
            if (band) {
              const one = { ...inside, ...band, start: inside.first, stop: inside.first + inside.samples,
                lower: band.low, upper: band.high, key: clip.path === itemPath ? item?.key : clip.filters.guard };
              const inspect = inspection({ one, rate, path: clip.path, query: clip.filters, clip: clip.retained }, signal);
              const rail = (key, label) => {
                const value = h("output", {}, String(one[key]));
                return h("label", {}, label, h("input", { type: "range", min: band.low, max: band.high,
                  "aria-label": label, value: one[key], on: { input(e) {
                    one[key] = e.target.valueAsNumber;
                    value.value = e.target.value;
                    inspect.refresh();
                  } } }), value);
              };
              inspect.element.querySelector("summary").after(h("div", { class: "acts" }, rail("lower", "Lower Hz"), rail("upper", "Upper Hz")));
              lab.replaceChildren(inspect.element);
            }
            return;
          }
          info.why = redrawn.why?.[0]?.message || NO_RAW;
        } catch (error) {
          if (signal.aborted) return;
          info.why = error.message;
        }
      }
      if (!info.why && info.areas.length && info.areas.every((one) => one.silent)) {
        info.why = "These clips contain parts stored as silence. Raw redraw is off here.";
      }
      setRaw(null, info.why);
      // An FFT can be longer than the selected interval. Keep the options editable.
      if (clip) stft.disabled = false;
      await metadataWork;
      if (signal.aborted) return;
      if (metadata) {
        const tiles = [];
        const found = await readTiles(at, signal, (one) => tiles.push(one), settings.plane);
        if (signal.aborted) return;
        showPicture(tiles);
        spectrumState.textContent = found ? SOURCE.stored : SOURCE.none;
        if (found) message.textContent = `Fixed resolution from stored tiles. Plane: ${found}.`;
        else {
          unavailable("No stored tiles fit this view.", signal);
          void channelLevels(at, signal);
        }
      } else {
        showPicture();
        spectrumState.textContent = SOURCE.none;
        unavailable(mediaError, signal);
        void channelLevels(at, signal);
      }
    } catch (error) {
      if (!signal.aborted) {
        showPicture();
        spectrumState.textContent = SOURCE.none;
        setRaw(null, clipInfo?.why);
        unavailable(error.message, signal);
        void channelLevels(at, signal);
      }
    }
  }

  let layerFlight;
  function update(onlyLayers) {
    if (!active || active.signal.aborted) return;
    layerFlight?.abort();
    layerFlight = new AbortController();
    clearPick();
    shown = blank();
    marks = [];
    list.replaceChildren();
    overlayState.textContent = "Loading visible items…";
    if (onlyLayers) {
      paintMarks();
      void overlays(area, layerFlight.signal);
      return;
    }
    flight?.abort();
    clearTimeout(timer);
    flight = new AbortController();
    clipInfo = undefined;
    withheld = [];
    withheldNote.hidden = true;
    levels.node.hidden = true;
    lab.replaceChildren();
    rawButton.hidden = true;
    measure.hidden = true;
    pieces = [];
    widths.hidden = true;
    exportStatus.textContent = "";
    colour();
    // Keep the averaging control usable while redrawing the same verified clip.
    if (!settingClip || !fits(area, settingClip.area)) setRaw(null, NO_RAW);
    spectrumState.textContent = source.storage ? "Loading spectrum…" : SOURCE.none;
    message.textContent = source.storage ? "" : NO_STORE;
    windowText.textContent = rangeText(area);
    const freqDigits = Math.max(5, Math.ceil(Math.log10(4e6 / Math.max(0.01, area.f1 - area.f0))));
    scaleF.replaceChildren(...ticks((part) => h("span", {}, (axes(area).hz(WIDTH * part) / 1e6).toFixed(freqDigits))));
    const digits = precision(area.t1 - area.t0);
    scaleT.replaceChildren(...ticks((part) => h("span", {}, labelOffset(axes(area).second(HEIGHT * part), digits))));
    updateBands();
    paintMarks();
    const at = area, signal = flight.signal, layerSignal = layerFlight.signal;
    timer = setTimeout(() => {
      if (!layerSignal.aborted) void overlays(at, layerSignal);
      if (!signal.aborted) {
        void measurementBands(at, signal);
        void spectrum(at, signal);
      }
    }, 90);
  }

  function move(next) {
    // A linked range can be shorter than the minimum for manual zooming.
    const fitted = next === startView ? startView : fitView(next, bounds);
    if (Object.keys(fitted).every((name) => area[name] === fitted[name])) return;
    area = fitted;
    update(false);
    if (!drag) remember();
  }

  function readPointer([x, y], pin) {
    slice.point(x, y, pin);
    if (tool !== "Reference" || !pieces.length) return;
    const scale = axes(area);
    const [narrow, wide] = thresholdWidths(pieces, area, scale.hz(x), scale.second(y));
    const text = (width) => width === null ? "not resolved" : hz(width);
    widths.textContent = `Peak widths at cursor: −3 dB ${text(narrow)} · −20 dB ${text(wide)}`;
    widths.hidden = false;
  }

  function point(event) {
    const at = coordinates(event, plot);
    readPointer(at, tool === "Reference" && event.type === "pointerdown");
    return at;
  }

  function showHover(at) {
    const under = hit(...at);
    const keys = under.map((one) => one.key).join();
    if (keys && keys === dismissedHits) return;
    dismissedHits = "";
    if (!keys) return hideHoverSoon();
    cancelHoverHide();
    if (keys === previousHits) return;
    previousHits = keys;
    hover.replaceChildren(h("ul", { class: "plain", "aria-label": "Items under the pointer" },
      under.slice(0, 6).map((one) => h("li", {}, label(one)))),
    h("span", {}, under.length > 6 ? `Click a mark to choose from all ${count(under.length)} marks.` : "Click a mark to choose."));
  }

  hover.addEventListener("pointerenter", cancelHoverHide);
  hover.addEventListener("pointerleave", hideHoverSoon);
  plot.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    clearHover();
    const at = point(event);
    if (tool === "Reference") return;
    drag = { point: at, to: at, before: area, box: tool === "Zoom box" };
    plot.setPointerCapture(event.pointerId);
  });
  plot.addEventListener("pointermove", (event) => {
    const at = point(event);
    if (!drag) {
      if (event.pointerType !== "touch") showHover(at);
      return;
    }
    drag.to = at;
    const dx = at[0] - drag.point[0], dy = at[1] - drag.point[1];
    if (drag.box) paintMarks();
    else if (Math.hypot(dx, dy) > 5) move(panView(drag.before, -dx / WIDTH, -dy / HEIGHT));
  });
  plot.addEventListener("pointercancel", () => { drag = null; paintMarks(); });
  plot.addEventListener("pointerup", (event) => {
    if (!drag) return;
    const { point: [x, y], box } = drag;
    drag = null;
    const [xx, yy] = point(event);
    if (box && Math.abs(x - xx) > 5 && Math.abs(y - yy) > 5) {
      const { hz, second } = axes(area);
      move({ f0: hz(Math.min(x, xx)), f1: hz(Math.max(x, xx)), t0: second(Math.min(y, yy)), t1: second(Math.max(y, yy)) });
    } else if (Math.hypot(x - xx, y - yy) > 5) remember();
    else {
      choices("Items here", hit(xx, yy));
    }
    paintMarks();
  });
  plot.addEventListener("pointerleave", () => { slice.clear(); widths.hidden = true; dismissedHits = ""; hideHoverSoon(); });
  plot.addEventListener("wheel", (event) => {
    event.preventDefault();
    // Browsers can turn Shift + vertical scroll into a horizontal wheel event.
    if (event.shiftKey || event.ctrlKey) {
      const delta = event.shiftKey && Math.abs(event.deltaX) > Math.abs(event.deltaY) ? event.deltaX : event.deltaY;
      if (delta) zoom(delta > 0 ? 1.5 : 1 / 1.5, ...coordinates(event, plot));
    } else move(panView(area, event.deltaX / 850, event.deltaY / 850));
  }, { passive: false });
  plot.addEventListener("keydown", (event) => {
    if (event.target !== plot || event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey || event.altKey) return;
    const key = event.key.toLowerCase();
    const nextTool = TOOLS.find(([shortcut]) => shortcut === key)?.[1];
    if (singleKeysEnabled() && !event.shiftKey && (nextTool || key === "a")) {
      event.preventDefault();
      if (!event.repeat) {
        if (nextTool) pickTool(nextTool);
        else auto.click();
      }
      return;
    }
    const pans = { ArrowUp: [0, -0.2], ArrowDown: [0, 0.2], ArrowLeft: [-0.2, 0], ArrowRight: [0.2, 0] };
    if (tool === "Reference" && (event.key === " " || Object.hasOwn(pans, event.key))) {
      const [dx, dy] = pans[event.key] || [0, 0];
      cursor = [Math.max(0, Math.min(WIDTH - 1, cursor[0] + dx * 5)), Math.max(0, Math.min(HEIGHT - 1, cursor[1] + dy * 5))];
      readPointer(cursor, event.key === " ");
    } else if (Object.hasOwn(pans, event.key)) move(panView(area, ...pans[event.key]));
    else if (event.key === "+" || event.key === "=") zoom(0.5);
    else if (event.key === "-" || event.key === "−") zoom(2);
    else if (event.key === "Enter") list.querySelector("button")?.focus();
    else return;
    event.preventDefault();
  });

  return {
    start() {
      active = new AbortController();
      const options = { capture: true, signal: active.signal };
      document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || event.defaultPrevented || !previousHits || document.querySelector("dialog[open]")) return;
        dismissedHits = previousHits;
        clearHover();
        event.preventDefault();
      }, options);
      document.addEventListener("focusin", (event) => {
        if (event.target.closest("dialog[open]")) clearHover();
      }, options);
      update(false);
    },
    stop() {
      active?.abort();
      clearHover();
      flight?.abort();
      layerFlight?.abort();
      clearTimeout(timer);
      showPicture();
      if (!metadata) metadataWork = null;
      clipWork = null;
    },
  };
}

const hasBounds = (row) => row.rate > 0 && row.seconds > 0 && row.high_hz > row.low_hz;

function picker(view, ctx) {
  const query = ctx.filters.q?.[0] || "";
  const sort = ctx.filters.order?.[0] || "newest";
  const choices = [["", "Any"], ["1", "Yes"], ["0", "No"]];
  const orders = [["newest", "Newest first"], ["oldest", "Oldest first"], ["frequency", "Centre frequency"], ["longest", "Longest first"]];
  const columns = ["Recording", "Receiver", "Centre frequency", "Band", "Duration", "Items", "Retained media"];
  const body = h("tbody");
  const table = h("div", { class: "wb-archive-table", tabindex: "0", role: "region", "aria-label": "Recording results", hidden: true },
    h("table", { "aria-label": "Recording archive" }, h("thead", {}, h("tr", {}, columns.map((label) => h("th", { scope: "col" }, label)))), body));
  const status = h("p", { role: "status", class: "quiet" });
  const more = button("More recordings", () => load(true));
  more.hidden = true;
  let after, listed = false, pending;
  const form = h("form", { class: "wb-controls", role: "search", "aria-label": "Find recordings", on: { submit(event) {
    event.preventDefault();
    void load();
  } } },
  field("Search recordings", { name: "q", type: "search", value: query, maxlength: 100, placeholder: "Receiver, date, MHz or recording ID",
    "aria-describedby": "wb-search-tip" }),
  field("Has spectrum", { name: "has_spectrum", options: choices, value: ctx.filters.has_spectrum?.[0], "aria-label": "Has spectrum" }),
  field("Has clips", { name: "has_clips", options: choices, value: ctx.filters.has_clips?.[0], "aria-label": "Has clips" }),
  field("Sort recordings", { name: "order", options: orders, value: sort, "aria-label": "Sort recordings" }),
  h("button", { type: "submit", class: "btn" }, "Search"));
  form.addEventListener("change", (event) => { if (event.target.matches("select")) form.requestSubmit(); });
  view.replaceChildren(...ctx.head("Choose a recording"), h("section", { class: "card wb-picker", "aria-label": "Choose a recording" },
    form, h("p", { id: "wb-search-tip", class: "quiet small" }, "Search by receiver or stage, UTC date (YYYY-MM-DD), centre frequency in MHz, or recording ID."),
    status, table, h("div", { class: "acts" }, more, anchor("Browse recordings", link("recordings")))));

  function record(row) {
    const filters = { recording: row.recording };
    const bands = row.low_hz == null || row.high_hz == null ? "Not known" : `${mhz(row.low_hz)} to ${mhz(row.high_hz)}`;
    const media = [];
    if (row.coverage?.spectrum?.state === "available") media.push(badge("Has spectrum", { tone: "good" }));
    if (row.coverage?.clips?.available > 0) media.push(badge("Has clips", { tone: "good" }));
    const time = full(row.start);
    return h("tr", {}, h("th", { scope: "row" }, anchor(time, link(hasBounds(row) ? "workbench" : "recordings", { filters }),
      { cls: "", aria: hasBounds(row) ? undefined : `${time}, recording details` })),
    h("td", {}, row.receiver || "Not known"), h("td", {}, row.centre_hz == null ? "Not known" : mhz(row.centre_hz)),
    h("td", {}, bands), h("td", {}, seconds(row.seconds)), h("td", {}, count(row.rows)),
    h("td", {}, h("div", { class: "wb-badges" }, media.length ? media : row.coverage ? "No retained media" : "Not catalogued")));
  }

  let applied;
  async function load(append = false) {
    pending?.abort();
    pending = new AbortController();
    const { signal } = pending;
    const advanceFocus = append && document.activeElement === more;
    if (!append) {
      applied = Object.fromEntries([...new FormData(form)].map(([key, value]) => [key, value.trim()]).filter(([, value]) => value));
      if (applied.order === "newest") delete applied.order;
      rememberFilters(ctx, applied);
      after = undefined;
      listed = false;
      body.replaceChildren();
      table.hidden = more.hidden = true;
    }
    status.textContent = "Loading recordings…";
    more.disabled = true;
    try {
      const { order: sort, ...filters } = applied;
      const page = await get("/recordings", { ...filters, sort, coverage: 1, limit: PAGE, after }, signal);
      if (signal.aborted) return;
      const rows = page.recordings.map(record);
      body.append(...rows);
      after = page.after;
      listed = true;
      const n = body.childElementCount;
      table.hidden = !n;
      status.textContent = n ? `${count(n)} ${n === 1 ? "recording" : "recordings"} shown.` : "No recordings match. Change the search or filters.";
      if (advanceFocus && [document.body, more].includes(document.activeElement)) rows[0]?.querySelector("a").focus();
      more.hidden = !after;
    } catch (error) {
      if (!signal.aborted) status.textContent = error.message;
    } finally {
      if (!signal.aborted) more.disabled = false;
    }
  }
  return { start() {
    if (!listed) void load();
    else {
      more.disabled = false;
      status.textContent = `${count(body.childElementCount)} recordings shown.`;
    }
  }, stop() { pending?.abort(); } };
}

function ready(view, ctx) {
  const uid = ctx.filters.recording?.[0], key = ctx.filters.key?.[0];
  if (!uid) return picker(view, ctx);
  let lifetime, built;
  async function start() {
    if (!view.isConnected || ctx.signal.aborted) return;
    if (built) { built.start(); return; }
    lifetime = new AbortController();
    const { signal } = lifetime;
    view.replaceChildren(...ctx.head(), note("Loading the workbench…"));
    try {
      const source = await get(`/recordings/${encodeURIComponent(uid)}/overlay-source`, { key }, signal);
      if (signal.aborted) return;
      if (!hasBounds(source)) {
        view.replaceChildren(...ctx.head(), note("This recording has no known time or frequency bounds for a waterfall."));
        return;
      }
      built = build(view, ctx, source);
      built.start();
    } catch (error) {
      if (!signal.aborted) view.replaceChildren(...ctx.head(), note(error.message),
        anchor("Browse recordings", link("recordings")));
    }
  }
  return { start, stop() { lifetime?.abort(); built?.stop(); } };
}

export default {
  title, styles: true,
  render(view, ctx) {
    const state = ready(view, ctx);
    kept.set(view, state);
    ctx.signal.addEventListener("abort", () => state.stop(), { once: true });
    void state.start();
  },
  leave(view) { kept.get(view)?.stop(); },
  resume(view) { void kept.get(view)?.start(); },
};

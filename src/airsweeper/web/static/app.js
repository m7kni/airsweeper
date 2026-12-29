import { conversations } from "./conversations.js";
import { messages } from "./messages.js";
import { Spectrum, mhz, signalCategory, stretches, waterfall, width } from "./charts.js";

const view = document.getElementById("view");
let repaint = () => {};
let chartBusy = () => false;
let routePending = false;
let turn = 0; // goes up with every change of view, so that late answers are dropped

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "class") node.className = value;
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

function isJson(answer) {
  const type = (answer.headers.get("content-type") || "").split(";", 1)[0].trim().toLowerCase();
  return type === "application/json" || type.endsWith("+json");
}

async function responseError(answer) {
  const body = isJson(answer) ? await answer.json().catch(() => null) : null;
  const message = typeof body?.error === "string" && body.error.trim() ? body.error : `The server returned HTTP ${answer.status}.`;
  return Object.assign(new Error(message), { status: answer.status });
}

async function get(path, query = {}) {
  const kept = Object.entries(query).filter(([, v]) => v !== "" && v !== 0 && v !== undefined);
  const answer = await fetch(`api/${path}?${new URLSearchParams(kept)}`);
  if (!answer.ok) throw await responseError(answer);
  if (!isJson(answer)) throw new Error("The server did not return JSON.");
  return answer.json();
}

const bytes = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${(n / 1e6).toFixed(0)} MB`);
const when = (text) => text.replace("T", " ").replace(/(\.\d+)?(Z|\+00:00)$/, " UTC");
const LEVELS = ["unknown", "likely", "measured", "decoded"];
const MEANING = {
  unknown: "Nothing recognised it",
  likely: "Fits in width, place and shape, but was not proved",
  measured: "The waveform has the timing or structure that defines this type",
  decoded: "Data was read and its error check was correct",
};

function level(name, disputed, meaning = MEANING[name]) {
  const n = LEVELS.indexOf(name);
  return el("span", { class: "level", title: meaning }, [1, 2, 3].map((i) => el("i", { class: i <= n ? "on" : "" })), name, disputed ? " (disputed)" : "");
}

function categoryMark(kind, name) {
  return el("span", { class: `signal-mark ${kind}`, ...(name ? { role: "img", "aria-label": name } : { "aria-hidden": "true" }) });
}

function label(s) {
  const { kind, name } = signalCategory(s);
  const text = s.type ? s.type.label : s.hint ? `Unknown, perhaps ${s.hint.label}` : "Unknown";
  return [categoryMark(kind, name), text, s.suspect ? el("span", { class: "quiet", title: s.suspect }, " (perhaps made in or near the receiver)") : ""];
}

function table(head, rows, sort) {
  const cells = head.map(([text, props = {}]) => {
    const key = sort && props.sort;
    const direction = key && key === sort.by ? props.direction : null;
    const mark = direction && el("span", { class: "sort-direction", "aria-hidden": "true" });
    return el("th", { class: props.num ? "num" : "", scope: "col", "aria-sort": direction },
      key ? el("button", { type: "button", onclick: () => sort.set(key) }, text, mark) : text);
  });
  const body = rows.map(({ href, cells: values }) =>
    el("tr", { "data-href": href, onclick: href ? (e) => { if (!e.target.closest("a, button")) location.hash = href; } : null },
      values.map((v, i) => el("td", { class: head[i][1]?.num ? "num" : "" }, v))));
  return el("div", { class: "scroll" }, el("table", {}, el("thead", {}, el("tr", {}, cells)), el("tbody", {}, body)));
}

function filterField(name, value, update) {
  return el("label", {}, `Filter ${name}`, el("input", { type: "search", value, oninput: (e) => update(e.target.value) }));
}

function filterRows(display, value) {
  const needle = value.trim().toLowerCase();
  let matches = 0;
  for (const tr of display.querySelector("tbody").children) {
    tr.hidden = Boolean(needle) && !Array.from(tr.children).some((td) => td.textContent.toLowerCase().includes(needle));
    if (!tr.hidden) matches++;
  }
  return matches;
}

function downloadSignals(display) {
  const commaSeparated = (cells) => cells.map((cell) => {
    // Quoting protects the CSV structure, not against formula evaluation in spreadsheets.
    const safe = /^[\s\p{Cc}]*[=+\-@＝＋－＠]|^[\t\r\n]/u.test(cell) ? `'${cell}` : cell;
    return `"${safe.replaceAll('"', '""')}"`;
  }).join(",");
  const lines = [commaSeparated(HEAD.map(([name]) => name))];
  for (const tr of display.querySelector("tbody").children) {
    if (!tr.hidden) lines.push(commaSeparated(Array.from(tr.children, (td) => td.textContent)));
  }
  const href = URL.createObjectURL(new Blob([lines.join("\r\n") + "\r\n"], { type: "text/csv;charset=utf-8" }));
  el("a", { href, download: "signals.csv" }).click();
  setTimeout(() => URL.revokeObjectURL(href), 10000);
}

const capital = (text) => text[0].toUpperCase() + text.slice(1);
const methods = (labels) => Object.entries(labels).map(([id, text]) => [id, capital(text.replace(/^(a|an|the|its) /, ""))]);
const joined = (items) => capital(items.map((m) => m.label).join("; ") || " ").trim();

const facts = (pairs) => el("dl", { class: "facts" }, pairs.filter(([, v]) => v !== null && v !== undefined && v !== "").map(([k, v]) => el("div", {}, el("dt", {}, k), el("dd", {}, v))));

// Directions match the fixed orders of the signals API.
const HEAD = [
  ["Frequency (MHz)", { num: true, sort: "frequency", direction: "ascending" }],
  ["Name", {}],
  ["Certainty", { sort: "certainty", direction: "descending" }],
  ["Width", { num: true, sort: "width", direction: "descending" }],
  ["Strength (dB)", { num: true, sort: "strength", direction: "descending" }],
  ["Heard", { num: true, sort: "visits", direction: "descending" }],
  ["Band", {}], ["Also heard as", {}],
];

const row = (s) => ({
  href: `#/signal/${s.id}`,
  cells: [
    el("a", { href: `#/signal/${s.id}` }, mhz(s.centre_hz)), label(s), level(s.certainty, s.disputed), width(s.width_hz), s.best_snr_db.toFixed(0),
    `${s.visits}x`, s.band || "", s.also.map((a) => a.type.label).join(", "),
  ],
});

// Spectrum and list ------------------------------------------------------------------------------------------------

const maxPage = 5000;
const clearFilters = { low: 0, high: 0, type: "", kind: "", certainty: "", found: "", basis: "", radio: "", limit: 200, text: "" };
const shown = { ...clearFilters, sort: "frequency", gaps: false };
const rangeHistory = [];
function clearOverviewFilters(overrides) {
  rangeHistory.length = 0;
  Object.assign(shown, clearFilters, overrides);
}

const overviewData = (status = get("status")) => Promise.all([status, get("slices"), get("detectors")]);

function spectrumLevels({ points, radios }, radio) {
  const top = Array(points).fill(null), mean = Array(points).fill(null);
  for (const r of radios) {
    if (radio && r.radio !== radio) continue;
    // Keep the mean from the same radio as the highest peak at each frequency.
    r.max_db.forEach((value, i) => {
      if (value !== null && (top[i] === null || value > top[i])) {
        top[i] = value;
        mean[i] = r.mean_db[i];
      }
    });
  }
  return { top, mean };
}

async function overview(mine, _id, prepared) {
  const [status, slices, types] = await (prepared ?? overviewData());
  if (mine !== turn) return;
  if (!slices.slices.length) {
    view.replaceChildren(el("section", { class: "panel" }, el("h1", {}, "Nothing has been recorded yet"),
      el("p", { class: "quiet" }, "Start a sweep with ", el("code", {}, "airsweeper run"), ", or try ", el("code", {}, "airsweeper demo"), " with no radio. Results show up here as they are made.")));
    return;
  }
  const chart = el("div", { class: "chart" });
  const empty = el("p", { class: "quiet", role: "status", hidden: true });
  const refreshError = el("div", { role: "alert" });
  const list = el("div");
  const count = el("p", { class: "quiet filter-count", role: "status" });
  const download = el("button", { type: "button", disabled: true, onclick: () => downloadSignals(display) }, "Download CSV");
  const filter = filterField("signals", shown.text, (value) => {
    shown.text = value;
    if (display) updateCount(filterRows(display, value));
  });
  const heading = el("h1");
  let more, display, loaded, totalSignals;
  function updateCount(matches) {
    const total = totalSignals === 1 ? "1 signal" : `${totalSignals} signals`;
    const partial = loaded < totalSignals ? `, the first ${loaded} are loaded` : "";
    const filtered = shown.text.trim() ? `. ${matches} of ${loaded} loaded signals match` : "";
    count.textContent = total + partial + filtered;
    download.disabled = matches === 0;
  }
  const bandList = el("details", { class: "bands", hidden: true });
  function bandChoice({ name, low_hz, high_hz }) {
    const button = el("button", { type: "button", onclick: () => {
      spectrum.onRange(low_hz, high_hz);
      back.focus();
    } }, `${name}: ${low_hz / 1e6} to ${high_hz / 1e6} MHz`);
    return el("li", {}, button);
  }
  const spectrum = new Spectrum(chart, {
    onRange: (low, high) => {
      if (mine !== turn || low >= high || (low === shown.low && high === shown.high)) return;
      rangeHistory.push({ low: shown.low, high: shown.high });
      Object.assign(shown, { low, high });
      fill();
    },
    onSignal: (id) => { location.hash = `#/signal/${id}`; },
  });
  chart.append(empty);
  const hovering = new Set(), held = new Set();
  chart.addEventListener("pointerenter", (e) => hovering.add(e.pointerId));
  chart.addEventListener("pointerleave", (e) => hovering.delete(e.pointerId));
  chart.addEventListener("pointerdown", (e) => held.add(e.pointerId));
  for (const event of ["pointerup", "pointercancel", "lostpointercapture"]) {
    chart.addEventListener(event, (e) => held.delete(e.pointerId));
  }
  chartBusy = () => hovering.size > 0 || held.size > 0 || bandList.open;
  const field = (name) => el("input", { class: "mhz", inputMode: "decimal", placeholder: name === "low" ? "lowest" : "highest", onchange: (e) => {
    const value = Math.round(Number(e.target.value) * 1e6) || 0;
    if (shown[name] !== value) rangeHistory.length = 0;
    shown[name] = value;
    fill();
  } });
  const low = field("low"), high = field("high");
  // Keep keyboard focus on Back after the last step, so a poll cannot replace the controls.
  const back = el("button", { type: "button", onclick: () => {
    if (mine !== turn || !rangeHistory.length) return;
    Object.assign(shown, rangeHistory.pop());
    fill();
  } }, "Back");
  const choice = (name, options) => el("select", { onchange: (e) => { shown[name] = e.target.value; fill(); } }, options.map(([v, t]) => el("option", { value: v, selected: shown[name] === v }, t)));
  const heard = types.types.filter((t) => t.heard).sort((a, b) => a.label.localeCompare(b.label));
  const radios = [...new Set(slices.slices.map((s) => s.radio))];
  if (radios.length === 1 || !radios.includes(shown.radio)) shown.radio = "";
  const controls = el("div", { class: "controls" },
    el("label", {}, "From (MHz)", low), el("label", {}, "To (MHz)", high),
    el("label", {}, "Type", choice("type", [["", "All types"], ["unknown", "Unknown"], ["weak", "Too weak to name"], ...heard.map((t) => [t.id, t.label])])),
    el("label", {}, "Show", choice("kind", [["", "Everything"], ["signal", "Signals"], ["interference", "Interference"], ["artefact", "Receiver artefacts"], ["suspect", "Perhaps made in or near the receiver"]])),
    el("label", {}, "At least", choice("certainty", [["", "Any certainty"], ["likely", "Likely"], ["measured", "Measured"], ["decoded", "Decoded"]])),
    el("label", {}, "Found by", choice("found", [["", "Any method"], ...methods(status.methods.found)])),
    el("label", {}, "Named by", choice("basis", [["", "Any method"], ...methods(status.methods.named)])),
    radios.length > 1 ? el("label", {}, "Radio", choice("radio", [["", "All radios"], ...radios.map((r) => [r, r])])) : null,
    back, el("button", { onclick: () => {
      clearOverviewFilters();
      for (const select of controls.querySelectorAll("select")) select.value = "";
      filter.querySelector("input").value = "";
      fill();
    } }, "Show everything"));
  view.replaceChildren(
    tiles(status),
    el("section", { class: "panel" }, heading, el("p", { class: "quiet" }, "Highest level heard, in dB over the noise. Drag across the chart to look closer. Frequencies that were not recorded are left out."), controls, refreshError, chart, bandList,
      el("ul", { class: "legend" }, el("li", {}, categoryMark("named"), "Named signal"), el("li", {}, categoryMark("unknown"), "Unknown"), el("li", {}, categoryMark("interference"), "Interference and receiver artefacts"))),
    el("section", { class: "panel" }, el("div", { class: "controls" }, filter, download),
      radios.length > 1 && el("p", { class: "quiet" }, "Radio selects signals heard by that radio. Names, strengths and visit counts include all radios."), count, list));

  async function fill(target = shown.limit, previous) {
    if (mine !== turn) return;
    const call = (fill.count = (fill.count || 0) + 1);
    back.setAttribute("aria-disabled", String(!rangeHistory.length));
    bandList.open = false;
    bandList.hidden = true;
    if (more) more.disabled = true;
    try {
      low.value = shown.low ? mhz(shown.low, shown.low % 1000 ? 6 : 3) : "";
      high.value = shown.high ? mhz(shown.high, shown.high % 1000 ? 6 : 3) : "";
      const { gaps, text, ...query } = shown;
      const own = slices.slices.filter((s) => !query.radio || s.radio === query.radio);
      const all = stretches(own, query.low, query.high, true);
      const covered = stretches(own, 0, 0, true).reduce((sum, p) => sum + p.high - p.low, 0);
      const span = all.length ? all.at(-1).high - all[0].low : 0;
      const parts = stretches(own, query.low, query.high, covered < 0.6 * span || gaps);
      const inverted = query.low && query.high && query.low > query.high;
      if (!parts.length) {
        heading.textContent = "Spectrum";
        setTitle(heading);
        empty.hidden = false;
        empty.textContent = inverted ? "From is above To. Nothing recorded in this range." : "Nothing recorded in this range.";
        repaint = () => spectrum.draw([], [], []);
        repaint();
      }
      const total = parts.reduce((sum, p) => sum + p.high - p.low, 0);
      // Refresh the entire prefix until the API limit requires an offset.
      const page = (offset) => get("signals", { ...query, limit: target, offset, prefix: target === maxPage ? 1 : 0 });
      let offset = previous?.signals.length || 0;
      let [found, ...spectra] = await Promise.all([
        inverted ? { total: 0, signals: [] } : page(offset),
        ...parts.map((p) => get("spectrum", { low: Math.floor(p.low), high: Math.ceil(p.high), points: Math.max(30, Math.round((1600 * (p.high - p.low)) / total)) })),
      ]);
      if (mine !== turn || call !== fill.count) return;
      const restarted = previous && (!previous.through || previous.through !== found.prefix?.before);
      if (restarted) {
        offset = 0;
        found = await page(0);
        if (mine !== turn || call !== fill.count) return;
      }
      const levels = spectra.map((s) => spectrumLevels(s, query.radio));
      const signals = offset ? [...previous.signals, ...found.signals] : found.signals;
      if (parts.length) {
        heading.textContent = query.low || query.high ? `${mhz(parts[0].low, 2)} to ${mhz(parts.at(-1).high, 2)} MHz` : "Everything heard";
        setTitle(heading);
        empty.hidden = true;
        let bands = [];
        repaint = () => spectrum.draw(parts, levels, signals, bands);
        repaint();
        // The plan is optional context. Neither a slow nor a failed reply holds up the chart or table.
        get("bands", { low: Math.floor(parts[0].low), high: Math.ceil(parts.at(-1).high) }).catch(() => null).then((plan) => {
          if (mine !== turn || call !== fill.count || !Array.isArray(plan?.bands) || !plan.bands.length) return;
          bands = plan.bands;
          repaint();
          bandList.replaceChildren(el("summary", {}, "Bands in this range"), el("ul", {}, bands.map(bandChoice)));
          bandList.hidden = false;
        });
      }
      shown.limit = target;
      const sort = { by: shown.sort, set: (by) => { shown.sort = by; fill(); } };
      more = found.signals.length > 0 && signals.length < found.total ? el("button", { onclick: () => {
        const sameQuery = Object.entries(query).every(([key, value]) => key === "limit" || shown[key] === value);
        const anchor = sameQuery && target === maxPage ? { signals, through: found.prefix?.through } : undefined;
        fill(Math.min(maxPage, target * 4), anchor);
      } }, "Show more") : null;
      loaded = signals.length;
      totalSignals = found.total;
      display = table(HEAD, signals.map(row), sort);
      updateCount(shown.text.trim() ? filterRows(display, shown.text) : loaded);
      list.replaceChildren(display,
        restarted ? el("p", { class: "quiet", role: "status" }, "The signal list changed. Showing the first page again.") : "",
        more ? el("p", {}, more) : "");
      refreshError.textContent = "";
    } catch (error) {
      if (mine === turn && call === fill.count) {
        if (!heading.textContent) heading.textContent = "Everything heard";
        if (more) more.disabled = false;
        refreshError.textContent = `Could not refresh the spectrum: ${error.message}`;
      }
    }
  }
  await fill();
}

function tiles(status) {
  const s = status.signals, r = status.recordings;
  const named = (s.likely || 0) + (s.measured || 0) + (s.decoded || 0);
  const all = Object.values(r).reduce((a, b) => a + b, 0);
  const done = (r.done || 0) + (r.removed || 0) + (r.failed || 0);
  const p = status.pass;
  const meter = (share) => { const bar = el("span"); bar.style.width = `${Math.round(100 * Math.min(1, share))}%`; return el("div", { class: "meter" }, bar); };
  return el("section", { class: "panel tiles" },
    el("div", {}, el("strong", {}, String(named)), el("span", {}, "signals named")),
    el("div", {}, el("strong", {}, String(s.unknown || 0)), el("span", {}, el("a", { href: "#/unknown" }, "unknown"), s.weak ? `, and ${s.weak} too weak to name` : "")),
    el("div", {}, el("strong", {}, `${done} of ${all}`), el("span", {}, "recordings analysed", r.failed ? `, ${r.failed} failed` : ""), meter(all ? done / all : 0)),
    p ? el("div", {}, el("strong", {}, `${p.recordings} of ${p.expected}`), el("span", {}, `recorded in pass "${p.name}"`), meter(p.recordings / p.expected)) : null,
    el("div", {}, el("strong", {}, bytes(status.used_bytes)), el("span", {}, `of recordings, ${bytes(status.free_bytes)} free`)));
}

// One signal --------------------------------------------------------------------------------------------------------

const PARTS = {
  occupied_hz: ["Occupied width", width], envelope_cv: ["Envelope variation", (v) => v.toFixed(2)], deviation_hz: ["Frequency deviation", width],
  levels: ["Frequency levels", String], line_hz: ["Symbol rate line", (v) => `${v.toFixed(1)} Hz`], line_db: ["Strength of that line", (v) => `${v.toFixed(1)} dB`],
  carrier_fraction: ["Power in the carrier", (v) => `${Math.round(v * 100)}%`], burst_s: ["Burst length", (v) => `${(v * 1000).toFixed(1)} ms`], repeat_s: ["Repeats every", (v) => `${v.toFixed(3)} s`],
  waveform: ["Shape", (v) => v.map((w) => w.replaceAll("_", " ")).join(", ")],
};

const measured = (m) => Object.entries(m || {}).filter(([, v]) => v !== null && v !== 0 && String(v) !== "").map(([k, v]) => {
  const [name, show] = PARTS[k] || [k.replaceAll("_", " "), String];
  return [name, show(v)];
});

const CUT_BYTES = 100_000_000;

function cutLink(o, text) {
  const pad = Math.max(2000, 0.1 * (o.high_hz - o.low_hz));
  const low = Math.round(o.low_hz - pad), high = Math.round(o.high_hz + pad);
  // Match the estimate in app.py, using the same rounded frequency bounds as the request.
  const bytesPerSecond = 1.6 * (high - low) * 8;
  let maxLength = CUT_BYTES / bytesPerSecond;
  if (bytesPerSecond * maxLength > CUT_BYTES) maxLength *= 1 - Number.EPSILON;
  const defaultLength = Math.min(o.seconds, maxLength);
  const field = (value) => el("input", { type: "number", step: "any", min: "0", value: String(value) });
  const from = field(0), length = field(defaultLength);
  const cutError = el("span", { role: "alert" });
  const button = el("button", { type: "button", onclick: async () => {
    cutError.textContent = "";
    const start = from.value === "" ? NaN : Number(from.value), seconds = Number(length.value);
    // Allow for rounding when adding two decimal inputs ending exactly at the recording length.
    if (!Number.isFinite(start) || !Number.isFinite(seconds) || start < 0 || start >= o.seconds ||
        seconds <= 0 || start + seconds - o.seconds > Number.EPSILON * o.seconds) {
      cutError.textContent = "Enter a start and a positive length within the recording.";
      return;
    }
    if (bytesPerSecond * seconds > CUT_BYTES) {
      cutError.textContent = "This cut would be over 100 MB. Choose a shorter length.";
      return;
    }
    const query = new URLSearchParams({ recording: o.recording, low, high, start, seconds });
    button.disabled = true;
    button.textContent = "Cutting";
    try {
      const answer = await fetch(`api/cut?${query}`);
      if (!answer.ok) throw await responseError(answer);
      const link = el("a", { href: URL.createObjectURL(await answer.blob()), download: `${o.recording_name}_${Math.round(o.centre_hz / 1000)}.tar` });
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    } catch (error) {
      cutError.textContent = ` ${error.message}`;
    } finally {
      button.textContent = text;
      button.disabled = false;
    }
  } }, text);
  return el("div", {},
    defaultLength < o.seconds ? el("p", { class: "quiet" }, "The starting length was shortened to fit the 100 MB download limit.") : null,
    el("div", { class: "controls" }, el("label", {}, "From (s)", from), el("label", {}, "Length (s)", length), button, cutError));
}

const waterfallColumns = 1400;

function waterfallView(picture, initial, recording, current, marks = []) {
  const defaultFloor = "0", defaultCeiling = "40";
  const host = el("div", { class: "chart" });
  const status = el("p", { class: "quiet waterfall-status", role: "status" });
  const bound = (name, value) => el("input", { type: "range", min: "-10", max: "117.5", step: "0.5",
    value, "aria-label": `${name} (dB)`, oninput: updateScale });
  const floor = bound("Floor", defaultFloor), ceiling = bound("Ceiling", defaultCeiling);
  const floorLabel = el("span"), ceilingLabel = el("span");
  const resetScale = el("button", { type: "button", onclick: () => {
    floor.value = defaultFloor;
    ceiling.value = defaultCeiling;
    updateScale();
  } }, "Reset scale");
  const frequency = () => el("input", { class: "mhz", type: "number", step: "any", inputMode: "decimal",
    oninput: () => {
      ++request; // A pending zoom must not overwrite a new edit.
      status.textContent = "";
      resetZoom.disabled = false;
    },
    onkeydown: (e) => { if (e.key === "Enter") applyRange(); },
  });
  const from = frequency(), to = frequency();
  const resetZoom = el("button", { type: "button", onclick: () => {
    ++request;
    if (data !== initial) chart.show(initial);
    data = initial;
    showRange();
    resetZoom.disabled = true;
    status.textContent = "";
  } }, "Reset zoom");
  picture.replaceChildren(el("p", { class: "quiet" }, "Enter a range or drag across the waterfall to zoom in frequency. Lower the ceiling to bring out weak signals."),
    el("div", { class: "controls" }, el("label", {}, floorLabel, floor), el("label", {}, ceilingLabel, ceiling), resetScale,
      el("label", {}, "From (MHz)", from), el("label", {}, "To (MHz)", to),
      el("button", { type: "button", onclick: applyRange }, "Apply range"), resetZoom), host, status);
  const gaps = initial.gaps;
  if (gaps.length) picture.append(el("p", { class: "quiet" }, `Lines across mark where samples are missing: ${gaps.slice(0, 50).map(([at, lost]) => `${lasting(lost)} at ${at.toFixed(2)} s`).join(", ")}${gaps.length > 50 ? `, and ${gaps.length - 50} more` : ""}. Times after a gap are too early by its length.`));
  let data = initial, request = 0;
  const chart = waterfall(host, marks, zoom, Number(floor.value), Number(ceiling.value));
  resetZoom.disabled = true;
  labelScale();
  chart.show(data);
  showRange();
  return chart.paint;

  function showRange() {
    from.value = String(data.low / 1e6);
    to.value = String(data.high / 1e6);
  }

  function applyRange() {
    const low = Math.round(Number(from.value) * 1e6), high = Math.round(Number(to.value) * 1e6);
    if (!from.value || !to.value || !(low < high)) {
      status.textContent = "Enter both frequencies with From below To.";
    } else if (low < Math.round(initial.low) || high > Math.round(initial.high)) {
      status.textContent = `Choose a range within ${initial.low / 1e6} to ${initial.high / 1e6} MHz.`;
    } else {
      zoom(low, high);
    }
  }

  function labelScale() {
    floorLabel.textContent = `Floor: ${floor.value} dB`;
    ceilingLabel.textContent = `Ceiling: ${ceiling.value} dB`;
  }

  function updateScale(e) {
    if (Number(floor.value) >= Number(ceiling.value)) {
      if (e?.target === floor) floor.value = String(Number(ceiling.value) - 0.5);
      else ceiling.value = String(Number(floor.value) + 0.5);
    }
    labelScale();
    chart.scale(Number(floor.value), Number(ceiling.value));
  }

  async function zoom(low, high) {
    if (!current()) return;
    const call = ++request;
    resetZoom.disabled = false;
    status.textContent = "Loading the selected frequency range";
    try {
      const next = await get(`waterfall/${recording}`, { low, high, columns: waterfallColumns });
      if (!current() || call !== request) return;
      chart.show(next);
      data = next;
      showRange();
      status.textContent = `Showing ${from.value} to ${to.value} MHz.`;
    } catch (error) {
      if (!current() || call !== request) return;
      showRange();
      status.textContent = `Could not zoom the waterfall: ${error.message}`;
      resetZoom.disabled = data === initial;
    }
  }
}

function recordingCallFields(o) {
  // Date only handles milliseconds. Parse the whole second in UTC, then keep the
  // fractional part at the call store's microsecond precision.
  const start = /^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?$/.exec(o.start);
  const base = start ? Date.parse(`${start[1]}T${start[2]}${start[4] || "Z"}`) : NaN;
  if (!Number.isFinite(base) || !Number.isFinite(o.seconds) || o.seconds <= 0) return null;
  const micros = Number((start[3] || "").slice(0, 6).padEnd(6, "0"));
  const stamp = (us) => `${new Date(base + Math.floor(us / 1e6) * 1000).toISOString().slice(0, 19)}.${String(us % 1e6).padStart(6, "0")}Z`;
  // Ceil the exclusive end to the next representable tick for sub-microsecond lengths.
  // Shift the decimal before rounding so a binary multiplication cannot add a tick.
  const [digits, exponent = "0"] = String(o.seconds).split("e");
  const end = micros + Math.ceil(Number(`${digits}e${Number(exponent) + 6}`));
  return { from: stamp(micros), to: stamp(end), low: mhz(Math.floor(o.low_hz), 6), high: mhz(Math.ceil(o.high_hz), 6) };
}

function captureFacts(recording) {
  const { gain, dropped, rate_hz, clip, error, turned_off, errors } = recording;
  return [
    ["Gain", gain],
    ["Samples lost", dropped == null ? "not checked" : dropped ? `${dropped} (${lasting(dropped / rate_hz)})` : "none"],
    ["Clipped", clip == null ? "" : clip > 0 && clip < 0.00001 ? "<0.001%" : `${(100 * clip).toFixed(3)}%`],
    ["Problem", error],
    ["Detectors turned off", turned_off?.join(", ")],
    ["Detectors that failed", errors?.join("; ")],
  ];
}

async function signal(mine, id) {
  const capability = get("status").catch(() => null);
  const s = await get(`signals/${id}`);
  if (mine !== turn) return;
  const best = s.observations.reduce((a, b) => (b.snr_db > a.snr_db ? b : a), s.observations[0]);
  const picture = el("div");
  const status = el("p", { class: "quiet", role: "status", "aria-atomic": "true" });
  let request = 0, selected;
  const visits = new Map(s.observations.map((o, i) => {
    const name = `visit ${i + 1}: ${o.recording_name}, ${when(o.start)}`;
    const button = el("button", { type: "button", "aria-controls": "visit-waterfall", "aria-pressed": "false",
      "aria-label": `Show waterfall for ${name}`, onclick: () => showWaterfall(o) }, "Show waterfall");
    return [o, { name, button, search: el("p", { hidden: true }) }];
  }));
  const reading = (o) => el("details", { open: o === best }, el("summary", {}, `${when(o.start)}: `, o.radio && `${o.radio}, `, o.type ? o.type.label : "unknown", ", ", o.certainty, `, ${o.snr_db} dB`, o.disputed ? ", disputed" : ""),
    el("p", {}, "Recording: ", el("a", { href: `#/recordings/${o.recording}` }, o.recording_name)),
    o.possible_overload ? el("p", { class: "warning" }, "Capture clipped. This observation may be an overload product.") : null,
    facts(captureFacts(o)),
    el("p", {}, visits.get(o).button),
    visits.get(o).search,
    o.capped ? el("p", { class: "warning" }, "The detector was surer than this. It is experimental, so its names are shown as likely at most.") : null,
    o.examined ? null : el("p", { class: "warning" }, "There was not enough time to examine this one."),
    facts([["Edges", `${mhz(o.low_hz)} to ${mhz(o.high_hz)} MHz`], ["On air", `${Math.round(o.duty * 100)}% of the time, ${o.bursts} ${o.bursts === 1 ? "burst" : "bursts"}`], [o.type?.id === "hopping" ? "Channels" : "Teeth", o.teeth && o.teeth.length], ["Found by", o.found_by && capital(o.found_by)], ["Named by", o.named_by && capital(o.named_by)], ...measured(o.measurements)]),
    o.evidence.length ? table([["Detector"], ["Says"], ["Certainty"], ["Score", { num: true }], ["Facts"]], o.evidence.map((e) => ({ cells: [
      e.detector, e.error ? `problem: ${e.error}` : e.type?.label || "", e.certainty ? level(e.certainty) : "", e.score === null ? "" : e.score.toFixed(2),
      Object.entries(e.facts).map(([k, v]) => `${k.replaceAll("_", " ")}: ${v}`).join(", ")] }))) : el("p", { class: "quiet" }, "No detector recognised anything here."),
    o.content.length ? el("div", {}, el("h2", {}, "Content"), o.content.map((c) => el("p", {}, c))) : null,
    o.samples_kept ? cutLink(o, "Download these samples") : el("p", { class: "quiet" }, "The samples were removed."));
  const users = s.possible_users || [];
  const meaning = s.capped ? "An experimental detector gave stronger evidence, but its names are shown as likely at most" : MEANING[s.certainty];
  view.replaceChildren(...[
    el("section", { class: "panel" }, el("p", {}, el("a", { href: "#/" }, "All signals")), el("h1", {}, `${mhz(s.centre_hz)} MHz: `, label(s)), el("p", { class: "quiet" }, s.description || "Nothing has recognised this signal. Signals that look alike are grouped, and its samples can be downloaded below."),
      facts([["Certainty", level(s.certainty, s.disputed, meaning)], ["What that means", meaning], ["Width", width(s.width_hz)], ["Best strength", `${s.best_snr_db} dB`], ["Found by", joined(s.found_by)], ["Named by", joined(s.named_by)], ["Doubt", s.suspect], ["Heard", `${s.visits}x`], ["First", when(s.first)], ["Last", when(s.last)], ["Band", s.band],
        ["Also heard as", s.also.map((a) => `${a.type.label} (${a.certainty}, ${a.visits}x)`).join(", ")], ["Group", s.group && el("a", { href: `#/unknown/${s.group}` }, "Signals like this one")]])),
    el("section", { class: "panel", id: "visit-waterfall", "aria-labelledby": "visit-waterfall-title" },
      el("h2", { id: "visit-waterfall-title" }, "Waterfall"), status, picture),
    users.length ? el("section", { class: "panel" }, el("h2", {}, "Who might this be?"), el("p", { class: "quiet" }, `From the public licence register for this frequency, as of ${s.register_date}. A match by frequency proves nothing: many users share a channel.`),
      table([["Organisation"], ["Licence"], ["Frequency (MHz)", { num: true }], ["Distance", { num: true }]], users.map((u) => ({ cells: [u.name || "not published", u.licence, mhz(u.hz), u.km === null ? "" : `about ${u.km} km`] }))), el("p", { class: "quiet" }, "Contains information from the Ofcom Wireless Telegraphy Register, © Ofcom, licensed under the Open Government Licence v3.0.")) : null,
    el("section", { class: "panel" }, el("h2", {}, "Each time it was heard"), s.observations.map(reading)),
    el("div", { class: "two" },
      s.band_detail ? el("section", { class: "panel" }, el("h2", {}, "What the band plan says"), facts([["Band", s.band_detail.name], ["From", `${mhz(s.band_detail.low_hz)} MHz`], ["To", `${mhz(s.band_detail.high_hz)} MHz`], ["Expected", s.band_detail.types.map((t) => t.label).join(", ")], ["Channel spacing", s.band_detail.raster_hz ? width(s.band_detail.raster_hz) : ""], ["Channel", s.channel], ["Allocated to", s.allocated_to.join(", ")], ["Source", s.band_detail.source]])) : null,
      s.neighbours.length ? el("section", { class: "panel" }, el("h2", {}, "Close by"), table([["Frequency (MHz)", { num: true }], ["Name"], ["Certainty"]], s.neighbours.map((n) => ({ href: `#/signal/${n.id}`, cells: [el("a", { href: `#/signal/${n.id}` }, mhz(n.centre_hz)), label(n), level(n.certainty, n.disputed)] })))) : null)].filter(Boolean));
  if (best) showWaterfall(best);
  capability.then((s) => {
    if (mine !== turn || !s?.conversation_search) return;
    for (const [o, { search }] of visits) {
      const fields = recordingCallFields(o);
      if (!fields) continue;
      search.append(el("button", { type: "button", onclick: () => {
        history.pushState({ calls: { fields, all: false, offset: 0, signal: id } }, "", "#/conversations");
        route(true);
      } }, "Find calls in this recording interval"));
      search.hidden = false;
    }
  });

  async function showWaterfall(o) {
    if (mine !== turn) return;
    const call = ++request;
    const current = () => mine === turn && call === request;
    const { name, button } = visits.get(o);
    selected?.setAttribute("aria-pressed", "false");
    selected = button;
    selected.setAttribute("aria-pressed", "true");
    repaint = () => {};
    picture.replaceChildren();
    status.textContent = `Loading the waterfall for ${name}`;
    try {
      const pad = Math.max(12000, 1.2 * (o.high_hz - o.low_hz));
      const data = await get(`waterfall/${o.recording}`, { low: Math.max(1, Math.round(o.low_hz - pad)), high: Math.round(o.high_hz + pad) });
      if (!current()) return;
      repaint = waterfallView(picture, data, o.recording, current, [o]);
      status.textContent = `Showing ${name}`;
    } catch (error) {
      if (!current()) return;
      picture.replaceChildren();
      status.textContent = `Waterfall unavailable for ${name}. ${error.message}`;
    }
  }
}

// Unknown groups ----------------------------------------------------------------------------------------------------

async function unknown(mine, only) {
  const g = await get("groups", { limit: 1000 });
  const members = only ? (await get("signals", { group: only, limit: 1000 })).signals : null;
  if (mine !== turn) return;
  if (members) {
    view.replaceChildren(el("section", { class: "panel" }, el("p", {}, el("a", { href: "#/unknown" }, "All groups")), el("h1", {}, `${members.length} unknown signals that look alike`), table(HEAD, members.map(row))));
    return;
  }
  view.replaceChildren(el("section", { class: "panel" }, el("h1", {}, "Unknown signals"),
    el("p", { class: "quiet" }, "Unknown signals with the same width, bursts and modulation are put together. A group says that they look alike, not what they are."),
    g.groups.length ? table([["Signals", { num: true }], ["Width", { num: true }], ["Shape"], ["Bursts"], ["Symbol rate", { num: true }], ["Heard at (MHz)"]], g.groups.map((x) => ({ href: `#/unknown/${x.id}`, cells: [
      el("a", { href: `#/unknown/${x.id}` }, String(x.size)), width(x.signature.occupied_hz), x.signature.waveform.map((w) => w.replaceAll("_", " ")).join(", "),
      x.signature.burst_s ? `${(x.signature.burst_s * 1000).toFixed(0)} ms${x.signature.repeat_s ? `, every ${x.signature.repeat_s.toFixed(2)} s` : ""}` : "steady",
      x.signature.line_hz ? x.signature.line_hz.toFixed(0) : "", x.signals.slice(0, 6).map((s) => mhz(s.centre_hz, 3)).join(", ") + (x.signals.length > 6 ? " and more" : "")] }))) : el("p", {}, "No two unknown signals look alike."),
    el("p", {}, `${g.ungrouped} more ${g.ungrouped === 1 ? "is" : "are"} unlike any other. `, el("a", { href: "#/", onclick: () => clearOverviewFilters({ type: "unknown" }) }, "List every unknown signal"))));
}

// Recordings --------------------------------------------------------------------------------------------------------

const lasting = (s) => s < 1 ? `${(1000 * s).toFixed(1)} ms` : `${s.toFixed(2)} s`;

async function recordings(mine, id) {
  if (id) {
    const one = await get(`recordings/${id}`);
    if (mine !== turn) return;
    const low = one.centre_hz - one.usable_hz / 2, high = one.centre_hz + one.usable_hz / 2;
    const found = await get("signals", { low, high, limit: 1000 });
    const picture = el("div", {}, el("div", { class: "chart" }, el("p", { class: "quiet" }, "Loading the waterfall"))), quiet = el("div");
    if (mine !== turn) return;
    view.replaceChildren(el("section", { class: "panel" }, el("p", {}, el("a", { href: "#/recordings" }, "All recordings")), el("h1", {}, `${mhz(low, 2)} to ${mhz(high, 2)} MHz`),
      facts([["Recorded", when(one.start)], ["Length", `${one.seconds.toFixed(1)} s`], ["Radio", one.radio], ...captureFacts(one),
        ["State", one.state], ["Not examined", one.not_examined ? String(one.not_examined) : ""], ["Stored as", `${one.format}, ${bytes(one.bytes)}`], ["Samples", one.samples_kept ? "kept" : "removed"], ["Analysed by", one.code_version && `airsweeper ${one.code_version}`]])),
      el("section", { class: "panel" }, picture), el("section", { class: "panel" }, el("h2", {}, "Heard in this range"), quiet, table(HEAD, found.signals.map(row))));
    get(`quiet/${id}`).then((q) => {
      const from = q.recordings === 1 ? "one recording" : `the average of ${q.recordings} recordings`;
      quiet.append(el("p", { class: "quiet" }, `From ${from}: ${q.verdict}. Shorter bursts and those at other times can be missed.`));
      if (q.faint.length) quiet.append(el("p", { class: "quiet" }, `Only in the average: ${q.faint.slice(0, 50).map((x) => `${mhz((x.low_hz + x.high_hz) / 2)} MHz (${x.over_db.toFixed(0)} dB)`).join(", ")}${q.faint.length > 50 ? `, and ${q.faint.length - 50} more` : ""}.`));
    }).catch(() => {});  // not analysed yet
    try {
      const data = await get(`waterfall/${id}`, { columns: waterfallColumns });
      if (mine !== turn) return;
      repaint = waterfallView(picture, data, id, () => mine === turn);
    } catch (error) {
      if (mine === turn) picture.replaceChildren(el("p", { class: "quiet" }, error.message));
    }
    return;
  }
  const r = await get("recordings", { limit: 5000 });
  if (mine !== turn) return;
  const display = table([["Range (MHz)", { num: true }], ["Recorded"], ["Radio"], ["Length", { num: true }], ["Gain", { num: true }], ["Lost samples", { num: true }], ["State"], ["Found", { num: true }], ["Named", { num: true }], ["Size", { num: true }]], r.recordings.map((x) => ({
    href: `#/recordings/${x.id}`, cells: [el("a", { href: `#/recordings/${x.id}` }, `${mhz(x.centre_hz - x.usable_hz / 2, 2)} to ${mhz(x.centre_hz + x.usable_hz / 2, 2)}`), when(x.start), x.radio, `${x.seconds.toFixed(0)} s`, x.gain === null ? "" : String(x.gain), x.dropped === null ? "?" : String(x.dropped), x.error ? `${x.state}: ${x.error}` : x.state, String(x.observations), String(x.named), x.samples_kept ? bytes(x.bytes) : "removed"] })));
  const status = el("p", { class: "quiet filter-count", role: "status" });
  const filter = filterField("recordings", "", (value) => {
    const matches = filterRows(display, value);
    status.textContent = value.trim() ? `${matches} of ${r.recordings.length} loaded recordings match.` : "";
  });
  view.replaceChildren(el("section", { class: "panel" }, el("h1", {}, "Recordings"), el("p", { class: "quiet" }, r.recordings.length < r.total
    ? `The first ${r.recordings.length} of ${r.total} recordings are loaded.` : "Every recording is listed, also when nothing was found in it."),
    el("div", { class: "controls" }, filter), status, display));
}

// Types -------------------------------------------------------------------------------------------------------------

async function types(mine) {
  const { types: all } = await get("detectors");
  if (mine !== turn) return;
  const state = (t) => t.recognition === "none" ? "cannot be recognised yet" : !t.detectors.length ? "group of types" : !t.available ? `needs ${t.missing.join(", ")}` : t.experimental ? "experimental" : t.weak ? "misses some" : "good";
  const tested = { real: "real and generated signals", synthetic: "generated signals", untested: "nothing" };
  const display = (list) => table([["Type"], ["State"], ["Tested against"], ["Heard", { num: true }], ["What it is"]], list.map((t) => ({ cells: [t.label, state(t), t.detectors.length ? tested[t.tested] : "", t.heard ? String(t.heard) : "", t.recognition === "none" && t.reason ? `${t.description} ${t.reason}` : t.description] })));
  const by = (a, b) => a.label.localeCompare(b.label);
  const recognised = display(all.filter((t) => t.recognition !== "none" && t.detectors.length).sort(by));
  const notYet = display(all.filter((t) => t.recognition === "none").sort(by));
  const status = el("p", { class: "quiet filter-count", role: "status" });
  const filter = filterField("types", "", (value) => {
    const matches = filterRows(recognised, value) + filterRows(notYet, value);
    status.textContent = value.trim() ? `${matches} types match.` : "";
  });
  const section = (title, text, list) => el("section", { class: "panel" }, el("h2", {}, title), el("p", { class: "quiet" }, text), list);
  view.replaceChildren(el("h1", {}, "What airsweeper knows"), el("div", { class: "controls" }, filter), status,
    section("Can be recognised", "Good means right in at least 90% of tests at 15 dB and hardly ever wrong. Misses some means fewer than 90%, though the names it gives are sound. Experimental ones were wrong too often, and are never shown as more than likely.", recognised),
    section("Known, but not recognised yet", "These are listed so that you know what an unknown signal could be.", notYet));
}

// Moving about ------------------------------------------------------------------------------------------------------

function setTitle(heading) {
  const title = heading ? `${heading.textContent.trim()} - airsweeper` : "airsweeper";
  if (document.title !== title) document.title = title;
}

async function route(moveFocus = false, prepared) {
  view.querySelector(".call-detail audio")?.pause();
  const mine = ++turn;
  const [, page = "", id = ""] = (location.hash || "#/").split("/");
  routePending = true;
  repaint = () => {};
  chartBusy = () => false;
  for (const link of document.querySelectorAll("nav a")) {
    const here = link.getAttribute("href") === `#/${page}` || (page === "signal" && link.getAttribute("href") === "#/");
    if (here) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  }
  try {
    await ({ signal, unknown, recordings, types,
      conversations: () => conversations(view, el, get, () => mine === turn),
      messages: () => messages(view, el, get, table, () => mine === turn),
    }[page] || overview)(mine, id, prepared);
  } catch (error) {
    if (mine === turn) view.replaceChildren(el("section", { class: "panel" }, el("h1", {}, "This could not be shown"), el("p", {}, error.message)));
  }
  if (mine !== turn) return;
  routePending = false;
  const heading = view.querySelector("h1");
  setTitle(heading);
  if (moveFocus && heading) {
    heading.setAttribute("tabindex", "-1");
    heading.focus({ preventScroll: true });
  }
  scrollTo(0, 0);
}

const onOverview = () => (location.hash || "#/") === "#/";

function canRefreshOverview() {
  const focused = document.activeElement?.closest("a[href], button, input, select, textarea, summary, [contenteditable]:not([contenteditable='false'])");
  return onOverview() && !routePending && scrollY < 50 && !(focused && view.contains(focused)) && !chartBusy();
}

let before = "";
async function pulse() {
  const line = document.getElementById("state"), notice = document.getElementById("notice");
  try {
    const s = await get("status");
    if (s.messages && !document.querySelector('nav a[href="#/messages"]')) {
      const link = el("a", { href: "#/messages" }, "Messages");
      if (location.hash === "#/messages") link.setAttribute("aria-current", "page");
      document.querySelector("nav").append(link);
    }
    const busy = s.parts.filter((p) => ["recording", "working", "paused", "retrying"].includes(p.state)).map((p) => (p.part === "analyse" ? `Analysing ${p.detail}` : `${p.part.replace("record:", "")}: ${p.state} ${p.detail}`));
    line.textContent = busy.join("; ") || `version ${s.version}`;
    const says = [];
    if (s.synthetic) says.push("These signals are invented. Nothing here was heard on the air.");
    if (s.country === "generic" && s.countries.length > 1) says.push(`No country is chosen, so bands have no names. Add --country NAME, or country = "NAME" in config.toml. There is: ${s.countries.filter((c) => c !== "generic").join(", ")}.`);
    const text = says.join(" ");
    if (notice.textContent !== text) {
      notice.hidden = !text;
      notice.textContent = text;
    }
    const now = JSON.stringify([s.recordings, s.signals]);
    if (!before || !onOverview()) before = now;
    else if (now !== before && canRefreshOverview()) {
      const mine = turn;
      const prepared = overviewData(s);
      await prepared.catch(() => {}); // The router still shows load errors if the view is idle.
      // The user may have started inspecting or navigated while the data was loading.
      if (mine === turn && canRefreshOverview()) {
        before = now;
        route(false, prepared);
      }
    }
  } catch { line.textContent = "The server does not answer."; }
  setTimeout(pulse, 5000);
}

addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    for (const tip of document.querySelectorAll(".chart .tip")) tip.hidden = true;
  }
});
addEventListener("hashchange", () => route(true));
let resizing;
addEventListener("resize", () => { clearTimeout(resizing); resizing = setTimeout(() => repaint(), 100); });
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => repaint());
route();
pulse();

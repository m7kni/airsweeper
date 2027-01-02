import { cut } from "../core/cut.js";
import { bookmarks } from "../actions/bookmark.js";
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h, styles } from "../core/dom.js";
import { anchor, field, note } from "../core/parts.js";
import { cursors } from "../core/cursors.js";
import { inspection } from "../core/inspect.js";
import { rememberFilters } from "../core/router.js";
import { palettes } from "../core/waterfall.js";
import { clipPicker } from "./measure/clip-picker.js";

const fields = ["first", "samples", "low", "high", "start", "stop", "lower", "upper", "contrast", "symbols"];
const prefix = (i, name) => i ? `b_${name}` : name;

function linked(place, filters, i, saved) {
  const one = { ...place };
  for (const key of saved ? fields : [...fields, "clip", "frequency"]) {
    const values = filters[prefix(i, key)];
    if (!values) continue;
    if (values.length !== 1 || (key !== "clip" && !/^\d+(?:\.\d+)?$/.test(values[0]))) {
      throw new Error("Give each measurement setting once, as a number.");
    }
    one[key] = key === "clip" ? values[0] : Number(values[0]);
  }
  if (filters[prefix(i, "first")] && !filters[prefix(i, "symbols")]) one.symbols = null;
  if ((one.first === undefined) !== (one.samples === undefined)
      || (one.first !== undefined && (![one.first, one.samples].every(Number.isSafeInteger) || one.samples < 1))) {
    throw new Error("Give a start sample and a positive whole number of samples.");
  }
  return one;
}

function pictureSettings({ palette, floor, ceiling }) {
  function db(values, fallback, low, high) {
    if (!values) return fallback;
    const value = Number(values[0]);
    if (values.length !== 1 || !Number.isInteger(value) || value < low || value > high) {
      throw new Error("Check the linked picture settings.");
    }
    return value;
  }
  if (palette && (palette.length !== 1 || !palettes.includes(palette[0]))) {
    throw new Error("Check the linked picture settings.");
  }
  return { palette: palette?.[0] ?? "Viridis", floor: db(floor, -115, -200, -80), ceiling: db(ceiling, -40, -75, 20) };
}

function endpoint({ recording, key, frequency }, saved) {
  if (key && !saved) return [`/items/${encodeURIComponent(key)}`, { recording }];
  // The current key guards every read, but the bookmark fixes the recording clock and channel.
  return [`/recordings/${encodeURIComponent(recording)}`, key ? { frequency, guard: key } : { frequency }];
}

function measure(path, query, { clip, first, samples, low, high }, signal) {
  return get(`${path}/measure`, { ...query, clip, first, samples, low, high }, signal);
}

async function resolve(place, signal, saved) {
  const { recording, key } = place;
  if (!recording || (!key && !(Number.isSafeInteger(place.frequency) && place.frequency > 0))) {
    throw new Error("Choose a result or a raw range in the workbench.");
  }
  const source = await get(`/recordings/${encodeURIComponent(recording)}/overlay-source`, { key }, signal);
  const { rate, item } = source;
  if (!source.storage || !rate) throw new Error("Measuring needs a retained raw clip and a known recording rate.");
  // A link back from a saved cut can still refer to a key moved by a newer decode.
  const byRange = saved || (place.clip && place.frequency && place.first !== undefined);
  const [path, query] = endpoint(place, byRange);
  const initial = await measure(path, query, place, signal);
  const clip = initial.retained;
  if (!clip || (place.clip && place.clip !== clip.clip) || clip.state !== "available" || clip.partly_silent) {
    throw new Error(initial.why?.[0]?.message || "No matching complete raw clip is available.");
  }
  const half = Math.floor(Math.min(clip.usable_hz, clip.rate_hz) / 2);
  const low = clip.centre_hz - half, high = clip.centre_hz + half;
  const first = place.first ?? clip.first, samples = place.samples ?? clip.samples;
  const one = { recording: source.recording, key: item?.key || "", frequency: byRange ? place.frequency : item?.freq_hz || place.frequency,
    clip: clip.clip, first, samples, low: place.low ?? low, high: place.high ?? high,
    contrast: place.contrast ?? 1, symbols: place.symbols ?? null,
    start: place.start ?? first, stop: place.stop ?? first + samples,
    lower: place.lower ?? place.low ?? low, upper: place.upper ?? place.high ?? high };
  if (![first, samples, one.low, one.high].every(Number.isSafeInteger) || samples <= 0 || first < clip.first
      || first + samples > clip.first + clip.samples || one.low < low || one.high > high || one.low >= one.high
      || !(one.contrast >= 0.4 && one.contrast <= 2.5)) throw new Error("This range does not fit the retained clip.");
  if (![one.start, one.stop, one.lower, one.upper].every(Number.isSafeInteger)
      || !(first <= one.start && one.start < one.stop && one.stop <= first + samples)
      || !(one.low <= one.lower && one.lower < one.upper && one.upper <= one.high)
      || (one.symbols !== null && !(Number.isInteger(one.symbols) && one.symbols >= 1 && one.symbols <= 4096))) {
    throw new Error("Check the linked cursors and symbol count.");
  }
  return { one, clip, rate, low, high, path, query, initial };
}

function panel(data, side, signal, change, picture, appearance, remember) {
  const { one, clip, rate, low, high, path, query } = data;
  const body = h("div"), actions = h("div", { class: "acts" });
  const inputs = {};
  function setting(key, label, min, max, step = "any") {
    const wrap = field(label, { type: "number", min, max, step, required: true });
    inputs[key] = wrap.querySelector("input");
    return wrap;
  }
  const form = h("form", { class: "acts ms-settings", on: { submit(event) {
    event.preventDefault();
    change(data, Object.fromEntries(Object.entries(inputs).map(([key, input]) => [key, input.valueAsNumber])));
  } } }, setting("time", "Offset (ms)", 0, clip.samples * 1000 / rate),
  setting("span", "Span (ms)", 0, clip.samples * 1000 / rate), setting("width", "Width (Hz)", 1, high - low, 1),
  setting("contrast", "Contrast", 0.4, 2.5, 0.1), h("button", { class: "btn small", type: "submit" }, "Apply"));
  function settings() {
    return { time: (one.first - clip.first) * 1000 / rate, span: one.samples * 1000 / rate,
      width: one.high - one.low, contrast: one.contrast };
  }
  let drawn, flight;
  async function draw(repaint = false, initial) {
    for (const [key, value] of Object.entries(settings())) inputs[key].value = value;
    if (repaint && drawn) { drawn.colour(); workbench(); return; }
    flight?.abort();
    flight = new AbortController();
    const active = AbortSignal.any([flight.signal, signal]);
    const params = { ...query, clip: one.clip, first: one.first, samples: one.samples };
    drawn = null;
    body.replaceChildren(note("Reading raw samples…"));
    actions.replaceChildren();
    try {
      const { image, trace, why } = initial ?? await measure(path, query, one, active);
      if (active.aborted) return;
      if (!image || !trace) throw new Error(why?.[0]?.message || "This view needs uninterrupted raw samples.");
      for (const reply of [image, trace]) {
        if (reply.source !== "raw" || !reply.whole || reply.clip !== one.clip || reply.silent.length) {
          throw new Error(reply.why?.[0]?.message || "This view needs uninterrupted raw samples.");
        }
      }
      drawn = cursors(one, rate, trace, image, appearance);
      const inspect = inspection(data, active);
      drawn.element.addEventListener("input", inspect.refresh);
      drawn.element.addEventListener("pointerup", inspect.refresh);
      body.replaceChildren(drawn.element,
        cut("Download between cursors (SigMF tar)", one.recording, one.key, () => drawn.valid() && ({
          first: one.start, samples: one.stop - one.start, low: one.lower, high: one.upper, clip: one.clip,
        }), active), inspect.element);
      actions.replaceChildren(back,
        ...["data", "meta"].map((type) => h("a", { class: "btn small", download: true,
          href: `/api/v1${path}/clip.sigmf-${type}?${new URLSearchParams(params)}` }, `SigMF ${type === "data" ? "samples" : "metadata"} · whole clip`)));
      workbench();
    } catch (error) {
      if (!active.aborted) body.replaceChildren(note(error.message));
    }
  }
  const back = anchor("Workbench", "", { cls: "btn small" });
  function workbench() {
    const { recording, key, first, samples, low, high, clip, contrast } = one;
    back.href = link("workbench", { filters: { ...picture, recording, key, first, samples, low, high, clip, contrast, frequency: query.frequency } });
  }
  body.addEventListener("input", remember);
  body.addEventListener("pointerup", remember);
  const heading = `${side} · ${one.frequency} Hz`;
  const element = h("section", { class: "card ms-panel", "aria-label": `Signal ${side}` },
    h("div", { class: "ms-labels" }, h("h2", {}, heading), actions), form, body);
  return { element, draw, settings, selected: () => !drawn || drawn.valid(), valid: () => drawn?.valid() && form.checkValidity()
    && Object.entries(settings()).every(([key, value]) => inputs[key].valueAsNumber === value) };
}

function resize(data, values) {
  const { clip, rate, one, low, high } = data;
  const first = clip.first + Math.round(values.time * rate / 1000), samples = Math.round(values.span * rate / 1000);
  const end = first + samples;
  if (samples < 1 || first < clip.first || end > clip.first + clip.samples || values.width > high - low) {
    throw new Error("These settings do not fit the retained samples. Shorten the span or unlock the scales.");
  }
  const left = Math.max(low, Math.min(high - values.width, Math.round((one.low + one.high - values.width) / 2)));
  const right = left + values.width;
  const result = { first, samples, low: left, high: right, contrast: values.contrast };
  // Never transfer a count to a different interval.
  if (one.start < first || one.stop > end || !(one.start < one.stop)) Object.assign(result, { start: first, stop: end, symbols: null });
  if (one.lower < left || one.upper > right || !(one.lower < one.upper)) Object.assign(result, { lower: left, upper: right });
  return result;
}

/** The comparison screen supplies its own pin addresses and scale switches. */
export async function render(view, ctx, places, switches, controls, tabs) {
  const id = ctx.filters.bookmark?.[0];
  const { signal } = ctx;
  const heading = (sub, right) => [...ctx.head(sub, controls ? [controls, right] : right), ...(tabs ? [tabs] : [])];
  const missing = places.flatMap((place, i) => place.recording && (place.key || ctx.filters[prefix(i, "frequency")]) ? [] : [i]);
  if (!id && missing.length) {
    view.replaceChildren(...heading(), clipPicker(ctx, places, missing));
    return;
  }
  view.replaceChildren(...heading(), note("Finding retained clips…"));
  try {
    await styles("screens/measure.css");
    const saved = id && await get(`/bookmarks/${encodeURIComponent(id)}`, {}, signal);
    if (saved && saved.views.length !== places.length) throw new Error("Use the original bookmark link to open all its signals.");
    const locks = { time: false, span: false, width: false, contrast: false, ...saved?.locks };
    const picture = Object.fromEntries(["average", "palette", "floor", "ceiling", "window", "size", "overlap", "plane", "type", "id", "check", "frames"]
      .map((k) => [k, ctx.filters[k]]));
    const appearance = pictureSettings(picture);
    // Paint whichever signal arrives first. Scale locks need both sets of bounds.
    const slots = places.map(() => note("Reading raw samples…"));
    const plots = h("div", { class: switches && "ms-pair", inert: true }, slots);
    view.replaceChildren(...heading(), plots);
    const panels = [];
    const data = await Promise.all((saved?.views || places).map(async (place, i) => {
      const { initial, ...d } = await resolve(linked(place, ctx.filters, i, saved), signal, Boolean(saved));
      if (!signal.aborted) {
        const p = panels[i] = panel(d, i ? "B" : "A", signal, change, picture, appearance, remember);
        slots[i].replaceWith(p.element);
        void p.draw(false, initial);
      }
      return d;
    }));
    if (signal.aborted) return;
    plots.inert = false;
    const [a, b] = data.map((d) => d.one);
    const source = { key: a.key, recording: a.recording, other: b?.key, second: b?.recording };
    const current = anchor("Current view", link(ctx.screen, ctx.address));
    for (const key of Object.keys(locks)) {
      const value = ctx.filters[`lock_${key}`];
      if (!value) continue;
      if (!switches || value.length !== 1 || !["0", "1"].includes(value[0])) throw new Error("Check the linked scale locks.");
      locks[key] = value[0] === "1";
    }
    function remember() {
      if (!panels.every((p) => p.selected())) return;
      const filters = id ? { bookmark: id } : { ...source, ...picture };
      data.forEach(({ one }, i) => {
        for (const key of fields) filters[prefix(i, key)] = one[key];
        if (!id) {
          filters[prefix(i, "clip")] = one.clip;
          filters[prefix(i, "frequency")] = one.frequency;
        }
      });
      if (switches) for (const [key, value] of Object.entries(locks)) filters[`lock_${key}`] = Number(value);
      current.href = link(ctx.screen, { filters });
      rememberFilters(ctx, filters);
    }
    const problem = h("p", { role: "alert", class: "problem" });
    function change(source, values) {
      try {
        const updates = data.map((d, i) => {
          if (d !== source && !Object.values(locks).some(Boolean)) return null;
          const chosen = panels[i].settings();
          for (const key of Object.keys(locks)) if (locks[key]) chosen[key] = values[key];
          try { return resize(d, source === d ? values : chosen); }
          catch (error) { throw new Error(`Signal ${i ? "B" : "A"}: ${error.message}`); }
        });
        updates.forEach((update, i) => {
          if (!update) return;
          const { one } = data[i];
          const same = Object.keys(update).every((key) => key === "contrast" || update[key] === one[key]);
          Object.assign(one, update);
          void panels[i].draw(same);
        });
        problem.textContent = "";
        remember();
        return true;
      } catch (error) { problem.textContent = error.message; return false; }
    }
    const save = bookmarks({ id, views: data.map((d) => d.one), note: saved?.note || "", locks }, () => panels.every((p) => p.valid()));
    const links = h("div", { class: "acts" }, current, a.key && b?.key && anchor("Source pair", link(ctx.screen, { filters: source })));
    view.replaceChildren(...heading("Offset from each clip start. Set cursors on the trace, then enter the number of symbols you counted.", links),
      ...(switches ? [switches(locks, (on) => on ? change(data[0], panels[0].settings()) : remember())] : []),
      problem, plots, save);
  } catch (error) {
    if (!signal.aborted) view.replaceChildren(...heading(), note(error.message), anchor("Open workbench", link("workbench")));
  }
}

export default {
  title: "Measure",
  render(view, ctx) {
    void render(view, ctx, [{ recording: ctx.filters.recording?.[0], key: ctx.filters.key?.[0] }]);
  },
};

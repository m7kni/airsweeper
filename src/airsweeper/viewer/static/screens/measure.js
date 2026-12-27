import { bookmarks } from "../actions/bookmark.js";
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h, styles } from "../core/dom.js";
import { anchor, field, note } from "../core/parts.js";
import { cursors } from "../core/cursors.js";

function endpoint({ recording, key, frequency }, saved) {
  if (key && !saved) return [`/items/${encodeURIComponent(key)}`, { recording }];
  // The current key guards every read, but the bookmark fixes the recording clock and channel.
  return [`/recordings/${encodeURIComponent(recording)}`, key ? { frequency, guard: key } : { frequency }];
}

async function resolve(place, signal, saved) {
  const { recording, key } = place;
  if (!recording || (!key && !(Number.isSafeInteger(place.frequency) && place.frequency > 0))) {
    throw new Error("Choose a result or a raw range in the workbench.");
  }
  const source = await get(`/recordings/${encodeURIComponent(recording)}/overlay-source`, { key }, signal);
  const { rate, item } = source;
  if (!source.storage || !rate) throw new Error("Measuring needs a retained raw clip and a known recording rate.");
  const [path, query] = endpoint(place, saved);
  const found = await get(`${path}/clips`, { ...query, first: place.first, samples: place.samples }, signal);
  const clip = found.clips.find((c) => (!place.clip || place.clip === c.clip) && c.state === "available" && !c.partly_silent);
  if (!clip) throw new Error(found.why[0]?.message || "No matching complete raw clip is available.");
  const half = Math.floor(Math.min(clip.usable_hz, clip.rate_hz) / 2);
  const low = clip.centre_hz - half, high = clip.centre_hz + half;
  const first = place.first ?? clip.first, samples = place.samples ?? clip.samples;
  const one = { recording: source.recording, key: item?.key || "", frequency: saved ? place.frequency : item?.freq_hz || place.frequency,
    clip: clip.clip, first, samples, low: place.low ?? low, high: place.high ?? high,
    contrast: place.contrast ?? 1, symbols: place.symbols ?? null,
    start: place.start ?? first, stop: place.stop ?? first + samples,
    lower: place.lower ?? place.low ?? low, upper: place.upper ?? place.high ?? high };
  if (![first, samples, one.low, one.high].every(Number.isSafeInteger) || samples <= 0 || first < clip.first
      || first + samples > clip.first + clip.samples || one.low < low || one.high > high || one.low >= one.high
      || !(one.contrast >= 0.4 && one.contrast <= 2.5)) throw new Error("This range does not fit the retained clip.");
  return { one, clip, rate, low, high, path, query };
}

function panel(data, side, signal, change) {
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
  async function draw(repaint = false) {
    for (const [key, value] of Object.entries(settings())) inputs[key].value = value;
    if (repaint && drawn) { drawn.colour(); return; }
    flight?.abort();
    flight = new AbortController();
    const active = AbortSignal.any([flight.signal, signal]);
    const params = { ...query, clip: one.clip, first: one.first, samples: one.samples };
    drawn = null;
    body.replaceChildren(note("Reading raw samples…"));
    actions.replaceChildren();
    try {
      const image = await get(`${path}/redraw`, { ...params, low: one.low, high: one.high }, active);
      const trace = await get(`${path}/trace`, { ...params, points: 4096 }, active);
      if (active.aborted) return;
      for (const reply of [image, trace]) {
        if (reply.source !== "raw" || !reply.whole || reply.clip !== one.clip || reply.silent.length) {
          throw new Error(reply.why?.[0]?.message || "This view needs uninterrupted raw samples.");
        }
      }
      drawn = cursors(one, rate, trace, image);
      body.replaceChildren(drawn.element);
      const filters = { recording: one.recording, key: one.key, first: one.first, samples: one.samples };
      actions.replaceChildren(anchor("Workbench", link("workbench", { filters }), { cls: "btn small" }),
        ...["data", "meta"].map((type) => h("a", { class: "btn small", download: true,
          href: `/api/v1${path}/clip.sigmf-${type}?${new URLSearchParams(params)}` }, `SigMF ${type === "data" ? "samples" : "metadata"}`)));
    } catch (error) {
      if (!active.aborted) body.replaceChildren(note(error.message));
    }
  }
  const heading = `${side} · ${one.frequency} Hz`;
  const element = h("section", { class: "card ms-panel", "aria-label": `Signal ${side}` },
    h("div", { class: "ms-labels" }, h("h2", {}, heading), actions), form, body);
  return { element, draw, settings, valid: () => drawn?.valid() && form.checkValidity()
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
export async function render(view, ctx, places, switches) {
  const id = ctx.filters.bookmark?.[0];
  const { signal } = ctx;
  view.replaceChildren(...ctx.head(), note("Finding retained clips…"));
  try {
    await styles("screens/measure.css");
    const saved = id && await get(`/bookmarks/${encodeURIComponent(id)}`, {}, signal);
    if (saved && saved.views.length !== places.length) throw new Error("Use the original bookmark link to open all its signals.");
    const data = await Promise.all((saved?.views || places).map((place) => resolve(place, signal, Boolean(saved))));
    if (signal.aborted) return;
    const locks = saved?.locks || { time: false, width: false, contrast: false };
    const problem = h("p", { role: "alert", class: "problem" });
    function change(source, values) {
      try {
        const updates = data.map((d, i) => {
          if (d !== source && !Object.values(locks).some(Boolean)) return null;
          const chosen = panels[i].settings();
          for (const key of Object.keys(locks)) if (locks[key]) chosen[key] = values[key];
          return resize(d, source === d ? values : chosen);
        });
        updates.forEach((update, i) => {
          if (!update) return;
          const { one } = data[i];
          const same = Object.keys(update).every((key) => key === "contrast" || update[key] === one[key]);
          Object.assign(one, update);
          void panels[i].draw(same);
        });
        problem.textContent = "";
        return true;
      } catch (error) { problem.textContent = error.message; return false; }
    }
    const panels = data.map((d, i) => panel(d, i ? "B" : "A", signal, change));
    const save = bookmarks({ id, views: data.map((d) => d.one), note: saved?.note || "", locks }, () => panels.every((p) => p.valid()));
    view.replaceChildren(...ctx.head("Offset from each clip start. Set cursors on the trace, then enter the number of symbols you counted."),
      ...(switches ? [switches(locks, () => change(data[0], panels[0].settings()))] : []), problem, ...panels.map((p) => p.element), save);
    for (const p of panels) void p.draw();
  } catch (error) {
    if (!signal.aborted) view.replaceChildren(...ctx.head(), note(error.message), anchor("Open workbench", link("workbench")));
  }
}

export default {
  title: "Measure",
  render(view, ctx) {
    const place = {};
    for (const key of ["recording", "key", "clip"]) place[key] = ctx.filters[key]?.[0];
    for (const key of ["first", "samples", "frequency", "low", "high", "contrast"]) if (ctx.filters[key]) place[key] = Number(ctx.filters[key][0]);
    void render(view, ctx, [place]);
  },
};

import { pinControls } from "../actions/compare.js";
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { check, note, tabs } from "../core/parts.js";
import { packetDiffView } from "./compare/diff.js";
import { render as renderMeasure } from "./measure.js";

function switches(locks, align) {
  const names = { time: "Time offset", span: "Span", width: "Frequency scale", contrast: "Contrast" };
  return h("div", { class: "acts", role: "group", "aria-label": "Match scales to A" },
    Object.entries(names).map(([key, label]) => {
      const text = () => `${label}: ${locks[key] ? "locked" : "independent"}`;
      const box = check(text(), { checked: locks[key], on: { change(event) {
        locks[key] = event.target.checked;
        if (!align(locks[key])) event.target.checked = locks[key] = false;
        box.querySelector("span").textContent = text();
      } } });
      return box;
    }));
}

async function hasClips(place, signal) {
  if (!place.key || !place.recording) return false;
  try {
    const stored = await get(`/items/${encodeURIComponent(place.key)}/media`, { recording: place.recording }, signal);
    return stored.samples?.state === "available" && Boolean(stored.samples.clips?.length);
  } catch (error) {
    if (signal.aborted) throw error;
    return false;
  }
}

export default {
  title: "Compare signals",
  styles: true,
  async render(view, ctx) {
    const { key, recording, other, second } = ctx.filters;
    const places = [{ key: key?.[0], recording: recording?.[0] }, { key: other?.[0], recording: second?.[0] }];
    const controls = pinControls(ctx.signal, !ctx.filters.bookmark && places.some((one) => !one.recording));
    const views = (active) => tabs("Compare views", [
      ["Packet diff", link(ctx.screen, { filters: ctx.filters, tab: "packet" }), active === "packet"],
      ["Signal compare", link(ctx.screen, { filters: ctx.filters, tab: "signal" }), active === "signal"],
    ]);
    let selected = ctx.tab === "packet" || ctx.tab === "signal" ? ctx.tab : null;
    if (!selected) {
      if (places.some((one) => !one.key || !one.recording)) selected = "signal";
      else {
        const clips = await Promise.all(places.map((place) => hasClips(place, ctx.signal)));
        if (ctx.signal.aborted) return;
        selected = clips.every(Boolean) ? "signal" : "packet";
      }
    }
    if (selected === "packet") {
      const heading = ctx.head("Compare decoded fields and frame bytes.", [controls]);
      const body = h("div");
      view.replaceChildren(...heading, views("packet"), body);
      if (places.some((one) => !one.key || !one.recording)) {
        body.replaceChildren(note("Choose two results to compare."));
        return;
      }
      body.replaceChildren(note("Reading both items…"));
      try {
        const [a, b] = await Promise.all(places.map((place) =>
          get(`/items/${encodeURIComponent(place.key)}`, { recording: place.recording }, ctx.signal)));
        if (ctx.signal.aborted) return;
        if (a.several || b.several) throw new Error("Choose the recording for each item.");
        body.replaceChildren(packetDiffView(a, b));
      } catch (error) {
        if (!ctx.signal.aborted) body.replaceChildren(note(error.message));
      }
      return;
    }
    void renderMeasure(view, ctx, places, switches, controls, views("signal"));
  },
};

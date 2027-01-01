import { link } from "../../core/address.js";
import { get } from "../../core/api.js";
import { h } from "../../core/dom.js";
import { mhz } from "../../core/format.js";
import { anchor, button, field } from "../../core/parts.js";
import { full } from "../../core/time.js";

const option = (value, text) => h("option", { value }, text);
const empty = (select, text) => { select.replaceChildren(option("", text)); };

/** Build a measurement address using only clip areas cleared by the server. */
export function clipPicker(ctx, places, missing) {
  const recordings = new Map();
  const status = h("p", { role: "status" });
  const more = button("Load older recordings", () => load(), { cls: "small" });
  const open = h("button", { class: "btn main", type: "submit", disabled: true },
    `${places.length === 2 ? "Compare" : "Measure"} selected clips`);
  let after;
  const ready = () => { open.disabled = !pickers.every(({ selected }) => selected()); };
  const pickers = missing.map((i) => {
    const source = field("Recording", { options: [["", "Choose a recording"]], on: { change: () => selectRecording() } });
    const retained = field("Retained clip", { options: [["", "Choose a recording first"]], disabled: true, on: { change: ready } });
    const rec = source.querySelector("select"), clip = retained.querySelector("select");
    const offset = field("Find clips from (s)", { type: "number", min: 0, step: "any", value: 0 });
    const stop = field("Find clips until (s)", { type: "number", min: 0, step: "any" });
    const first = offset.querySelector("input"), end = stop.querySelector("input");
    const range = h("div", { class: "acts", hidden: true }, offset, stop,
      button("Find clips in this range", () => search(), { cls: "small" }));
    const reply = h("p", { role: "status", class: "quiet" });
    let flight, clips = [];
    function selectRecording() {
      first.value = "0";
      end.value = recordings.get(rec.value)?.seconds ?? "";
      range.hidden = !rec.value;
      void search();
    }
    async function search() {
      flight?.abort();
      flight = new AbortController();
      const signal = AbortSignal.any([ctx.signal, flight.signal]);
      clips = [];
      clip.disabled = true;
      empty(clip, rec.value ? "Choose a clip" : "Choose a recording first");
      reply.textContent = "";
      ready();
      const one = recordings.get(rec.value);
      if (!one) return;
      const start = Math.round(first.valueAsNumber * one.rate), endSample = Math.round(end.valueAsNumber * one.rate);
      if (!(start >= 0 && start < endSample && endSample <= Math.round(one.seconds * one.rate))) {
        reply.textContent = "Choose a start and end inside this recording.";
        return;
      }
      reply.textContent = "Finding retained clips…";
      try {
        const result = await get(`/recordings/${encodeURIComponent(one.recording)}/clip-areas`, {
          first: start, samples: endSample - start, low: Math.max(0, one.low_hz), high: one.high_hz,
        }, signal);
        if (signal.aborted) return;
        clips = result.clips.filter((cut) => cut.state === "available" && !cut.partly_silent);
        clip.append(...clips.map((cut, n) => option(n, `${Number((cut.first / one.rate).toFixed(4))} s · ${mhz(cut.centre_hz)} · ${Number(cut.seconds.toFixed(4))} s long`)));
        clip.disabled = !clips.length;
        reply.textContent = result.complete ? clips.length ? "" : result.why?.[0]?.message || "No complete raw clips in this range."
          : "This list may be incomplete. Narrow the time range to find more clips.";
      } catch (error) {
        if (!signal.aborted) reply.textContent = error.message;
      }
    }
    return {
      element: h("fieldset", {}, h("legend", {}, `Choose signal ${i ? "B" : "A"}`), h("div", { class: "acts" }, source, retained), range, reply),
      recording: rec,
      selected: () => clip.value === "" ? null : clips[Number(clip.value)],
      i,
    };
  });
  async function load() {
    more.disabled = true;
    status.textContent = "Loading recordings…";
    try {
      const result = await get("/recordings", { limit: 50, after }, ctx.signal);
      if (ctx.signal.aborted) return;
      for (const one of result.recordings) {
        if (recordings.has(one.recording) || !(one.rate > 0 && one.seconds > 0 && one.high_hz > Math.max(0, one.low_hz))) continue;
        recordings.set(one.recording, one);
        const text = `${full(Date.parse(one.start))} · ${mhz(one.centre_hz)}`;
        for (const { recording } of pickers) recording.append(option(one.recording, text));
      }
      after = result.after;
      more.firstElementChild.textContent = "Load older recordings";
      more.hidden = !after;
      status.textContent = recordings.size ? "" : "No recordings with known time and frequency bounds on this page.";
    } catch (error) {
      if (!ctx.signal.aborted) {
        status.textContent = error.message;
        more.firstElementChild.textContent = "Retry recordings";
        more.hidden = false;
      }
    } finally {
      more.disabled = false;
    }
  }
  const form = h("form", { on: { submit(event) {
    event.preventDefault();
    const filters = { ...ctx.filters };
    for (const { i, selected } of pickers) {
      const choice = selected();
      if (!choice) return;
      const side = i ? "b_" : "";
      // An earlier partial address must not limit the newly chosen clip.
      for (const name of ["first", "samples", "low", "high", "start", "stop", "lower", "upper", "contrast", "symbols", "clip", "frequency"]) {
        delete filters[side + name];
      }
      delete filters[i ? "other" : "key"];
      Object.assign(filters, {
        [i ? "second" : "recording"]: choice.recording,
        [`${side}clip`]: choice.clip, [`${side}frequency`]: choice.centre_hz,
        [`${side}first`]: choice.first, [`${side}samples`]: choice.samples,
      });
    }
    ctx.go(link(ctx.screen, { filters }));
  } } }, pickers.map(({ element }) => element), h("div", { class: "acts" }, open, more,
    anchor("Open workbench", link("workbench"))), status);
  void load();
  return h("section", { class: "card" }, h("h2", {}, "Choose retained clips"), form);
}

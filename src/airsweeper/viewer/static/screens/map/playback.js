import { h } from "../../core/dom.js";
import { button, field } from "../../core/parts.js";
import { rememberFilters } from "../../core/router.js";
import { full } from "../../core/time.js";

/** Match the API's UTC microsecond stamps without rounding a cutoff up to a report. */
export function replayTime(ctx) {
  const value = ctx.filters.replay?.[0];
  const ms = Date.parse(value);
  if (!Number.isFinite(ms)) return;
  const fraction = value.match(/\.(\d+)/)?.[1] || "";
  return new Date(ms).toISOString().slice(0, -1) + fraction.padEnd(6, "0").slice(3, 6) + "Z";
}

/** Scrub between distinct reports rather than waiting through hours with no reception. */
export function playback(points, ctx, signal, seek) {
  const times = [...new Set(points.map((p) => p.t))].reverse();
  const end = times.length - 1;
  const requested = replayTime(ctx);
  // A cutoff inherited from another station may precede every fix on this page.
  // Keep it as a scrub stop, not as a report or an extra day of reception.
  const start = requested && requested < times[0] ? -1 : 0;
  let index = requested ? times.findLastIndex((t) => t <= requested) : end;
  let timer, speed = 1;
  const slider = h("input", { type: "range", min: start, max: end, value: index, "aria-label": "Replay time",
    on: { input: () => { pause(); move(slider.valueAsNumber); } } });
  const readout = h("output");
  const play = button("Play", () => {
    if (timer) return pause();
    if (index === end) move(start);
    play.textContent = "Pause";
    schedule();
  }, { cls: "small", disabled: start === end });
  const rate = field("Replay speed", { name: "rate", value: 1, options: [1, 2, 4, 8].map((n) => [n, `${n}×`]),
    on: { change: (e) => { speed = Number(e.target.value); if (timer) schedule(); } } });
  const days = new Map();
  times.forEach((t, i) => { if (!days.has(t.slice(0, 10))) days.set(t.slice(0, 10), i); });
  const day = field("Days with reports (UTC)", { name: "day", options: [...days].map(([d, i]) => [i, d]),
    on: { change: (e) => { pause(); move(Number(e.target.value)); } } });
  function move(i, save = true) {
    index = i;
    slider.value = i;
    const time = i < 0 ? requested : times[i];
    readout.textContent = full(time);
    slider.setAttribute("aria-valuetext", readout.textContent);
    day.querySelector("select").value = i < 0 ? "" : days.get(time.slice(0, 10));
    if (save) rememberFilters(ctx, { ...ctx.filters, replay: i === end ? undefined : time });
    seek(time);
  }
  function pause() {
    clearTimeout(timer);
    timer = null;
    play.textContent = "Play";
  }
  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (!slider.isConnected) return pause();
      move(index + 1);
      if (index === end) pause();
      else schedule();
    }, 1000 / speed);
  }
  signal.addEventListener("abort", pause, { once: true });
  move(index, false);
  return { controls: h("div", { class: "map-controls" }, play, slider, readout, rate, day),
    jump(t) { pause(); move(times.indexOf(t)); } };
}

/** Preserve the ends of every continuous run. Never decimate an isolated station. */
export function segments(points, address, all, screen) {
  const links = new Map();
  const starts = new Set(points);
  const lookup = new Map(points.map((p) => [address(p), p]));
  for (const p of points) {
    const before = p.previous && lookup.get(address(p.previous));
    if (!before) continue;
    links.set(before, p);
    starts.delete(p);
  }
  const lines = [];
  for (const start of starts) {
    let from = screen(start);
    for (let next = links.get(start); next; next = links.get(next)) {
      const to = screen(next);
      if (!all && links.has(next) && Math.hypot(from[0] - to[0], from[1] - to[1]) < 5) continue;
      lines.push({ from, to, point: next });
      from = to;
    }
  }
  return lines;
}

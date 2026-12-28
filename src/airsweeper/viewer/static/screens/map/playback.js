import { h } from "../../core/dom.js";
import { button, field } from "../../core/parts.js";
import { rememberFilters } from "../../core/router.js";
import { full } from "../../core/time.js";

/** Scrub between distinct reports rather than waiting through hours with no reception. */
export function playback(points, ctx, seek) {
  const times = [...new Set(points.map((p) => p.t))].reverse();
  const end = times.length - 1;
  const requested = Date.parse(ctx.filters.replay?.[0]);
  const exact = times.indexOf(ctx.filters.replay?.[0]);
  let index = exact >= 0 ? exact : Number.isFinite(requested)
    ? Math.max(0, times.findLastIndex((t) => Date.parse(t) <= requested)) : end;
  let timer, speed = 1;
  const slider = h("input", { type: "range", min: 0, max: end, value: index, "aria-label": "Replay time",
    on: { input: () => { pause(); move(slider.valueAsNumber); } } });
  const readout = h("output");
  const play = button("Play", () => {
    if (timer) return pause();
    if (index === end) move(0);
    play.textContent = "Pause";
    schedule();
  }, { cls: "small", disabled: !end });
  const rate = field("Replay speed", { name: "rate", value: 1, options: [1, 2, 4, 8].map((n) => [n, `${n}×`]),
    on: { change: (e) => { speed = Number(e.target.value); if (timer) schedule(); } } });
  const days = new Map();
  times.forEach((t, i) => { if (!days.has(t.slice(0, 10))) days.set(t.slice(0, 10), i); });
  const day = field("Days with reports (UTC)", { name: "day", options: [...days].map(([d, i]) => [i, d]),
    on: { change: (e) => { pause(); move(Number(e.target.value)); } } });
  function move(i, save = true) {
    index = i;
    slider.value = i;
    readout.textContent = full(times[i]);
    slider.setAttribute("aria-valuetext", readout.textContent);
    day.querySelector("select").value = days.get(times[i].slice(0, 10));
    seek(times[i]);
    if (save) rememberFilters(ctx, { ...ctx.filters, replay: i === end ? undefined : times[i] });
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
  ctx.signal.addEventListener("abort", pause, { once: true });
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

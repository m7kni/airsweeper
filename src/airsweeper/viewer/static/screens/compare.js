import { pinControls } from "../actions/compare.js";
import { h } from "../core/dom.js";
import { check } from "../core/parts.js";
import { render } from "./measure.js";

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

export default {
  title: "Compare signals",
  render(view, ctx) {
    const { key, recording, other, second } = ctx.filters;
    const places = [{ key: key?.[0], recording: recording?.[0] }, { key: other?.[0], recording: second?.[0] }];
    void render(view, ctx, places, switches, pinControls(ctx.signal, !ctx.filters.bookmark && places.some((one) => !one.recording)));
  },
};

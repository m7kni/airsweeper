// One floating label for every element with data-tip. It also shows on keyboard focus.
import { h } from "./dom.js";

const box = h("div", { class: "tip", hidden: true });

export const hideTip = () => (box.hidden = true);

export function showTip(text, x, y) {
  box.textContent = text;
  box.hidden = false;
  const { width, height } = box.getBoundingClientRect();
  box.style.left = `${Math.max(6, Math.min(innerWidth - width - 6, x + 12))}px`;
  box.style.top = `${y - height - 10 < 4 ? y + 18 : y - height - 10}px`;
}

export function startTips() {
  document.body.append(box);
  document.addEventListener("pointermove", (event) => {
    if (event.target.closest("[data-line]")) return; // the chart shows its own
    const at = event.target.closest("[data-tip]");
    if (at) showTip(at.dataset.tip, event.clientX, event.clientY);
    else hideTip();
  });
  document.addEventListener("focusin", (event) => {
    const at = event.target.closest("[data-tip]");
    if (!at?.matches(":focus-visible")) return hideTip();
    const r = at.getBoundingClientRect();
    return showTip(at.dataset.tip, r.left + r.width / 2, r.top);
  });
  document.addEventListener("scroll", hideTip, true);
}

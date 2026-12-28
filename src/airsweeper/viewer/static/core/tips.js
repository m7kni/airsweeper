// One floating label for data-tip elements and chart values.
import { h } from "./dom.js";

const box = h("div", { class: "tip", hidden: true });
const triggers = "[data-tip], [data-line]";
const openDialog = "dialog[open]";
let hover, focus, owner, dismissedHover, dismissedFocus, timer;

function cancelHide() {
  clearTimeout(timer);
  timer = undefined;
}

function clear() {
  cancelHide();
  box.hidden = true;
  owner = undefined;
}

function reveal(at, text, x, top, bottom = top) {
  // The shared box is outside the modal and cannot receive pointer input there.
  if (at?.closest(openDialog)) return clear();
  cancelHide();
  owner = at;
  box.textContent = text;
  box.hidden = false;
  const { width, height } = box.getBoundingClientRect();
  const y = top - height - 6 >= 6 ? top - height - 6 : bottom + 6;
  box.style.left = `${Math.max(6, Math.min(innerWidth - width - 6, x(width)))}px`;
  box.style.top = `${Math.max(6, Math.min(innerHeight - height - 6, y))}px`;
}

function anchor(at) {
  if (at === owner) return cancelHide();
  const r = at.getBoundingClientRect();
  reveal(at, at.dataset.tip, (width) => r.left + (r.width - width) / 2, r.top, r.bottom);
}

function leaveSoon() {
  if (box.hidden || timer !== undefined) return;
  // Give the pointer time to cross the gap. The focused hint still belongs to the keyboard.
  timer = setTimeout(() => {
    timer = undefined;
    if (focus?.isConnected && focus !== dismissedFocus) {
      if (focus.dataset.tip) return anchor(focus);
      if (owner === focus) return;
    }
    clear();
  }, 300);
}

// Line charts supply their own value and position, but use the same hover and Escape behaviour.
export function showTip(text, x, y) {
  const at = hover?.matches("[data-line]") ? hover : focus;
  if (at && (at === dismissedHover || at === dismissedFocus)) return;
  reveal(at, text, () => x + 12, y - 4, y + 12);
}

export function hideTip() {
  if (!owner?.dataset.tip) leaveSoon();
}

export function startTips() {
  document.body.append(box);
  document.addEventListener("pointerover", (event) => {
    if (event.pointerType === "touch") return;
    if (event.target === box) return cancelHide();
    hover = event.target.closest(triggers);
    if (hover !== dismissedHover) dismissedHover = undefined;
    if (hover?.matches("[data-line]")) return; // the chart will show its own value
    if (hover?.dataset.tip && hover !== dismissedHover) anchor(hover);
    else if (owner !== focus) leaveSoon();
  });
  document.addEventListener("pointerout", (event) => {
    if (event.relatedTarget || event.pointerType === "touch") return;
    hover = dismissedHover = undefined;
    leaveSoon();
  });
  document.addEventListener("focusin", (event) => {
    if (event.target.closest(openDialog)) return clear();
    // Opening a chart point moves focus to its details. The chart hint is no longer needed.
    if (owner?.matches("[data-line]") && !owner.contains(event.target)) clear();
    if (!event.target.matches(":focus-visible")) return;
    focus = event.target.closest(triggers);
    if (focus?.dataset.tip) anchor(focus);
  });
  document.addEventListener("focusout", () => {
    if (owner && owner === focus && hover !== focus && !box.matches(":hover")) clear();
    focus = dismissedFocus = undefined;
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented || box.hidden) return;
    if (document.querySelector(openDialog)) return clear(); // let the browser close the modal
    dismissedHover = box.matches(":hover") ? owner : hover;
    dismissedFocus = focus;
    clear();
    event.preventDefault();
  }, true);
  document.addEventListener("scroll", clear, true);
  window.addEventListener("hashchange", clear);
}

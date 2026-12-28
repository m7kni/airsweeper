// Keep the keyboard's place when a redraw replaces the control that had it.
//
// A control is found again by its id, or by its data-name inside the row with the same data-key.
// button() sets data-name. If rows are still loading, the place waits until a later redraw.
import { $, $$ } from "./dom.js";

let waiting = null;

const heading = () => $("#view h1");
const idle = () => [null, document.body, heading()].includes(document.activeElement);
const same = (query, attribute, value, from) => $$(query, from).find((el) => el.getAttribute(attribute) === value);

export function mark(el = document.activeElement) {
  if (!el || el === document.body) return null;
  return {
    el,
    id: el.id,
    name: el.getAttribute("data-name"),
    key: el.closest("[data-key]")?.getAttribute("data-key"),
  };
}

function find({ el, id, name, key }) {
  if (el.isConnected) return el;
  if (id) return document.getElementById(id);
  const row = key && same("[data-key]", "data-key", key);
  if (key && !row) return null;
  return (name && same("[data-name]", "data-name", name, row || document)) || (row && $("[data-open]", row));
}

export function restore(place) {
  if (!place) return;
  const el = find(place);
  waiting = el ? null : place;
  (el || heading())?.focus({ preventScroll: true });
}

/** Run a function that replaces part of the page, then give the focus back if it was lost. */
export function redraw(draw) {
  const place = waiting && idle() ? waiting : mark();
  waiting = null;
  draw();
  if (place && idle()) restore(place);
}

/** Restore the chosen column after sorting, ready for Enter to reverse the order. */
export function keepSortFocus(content, go) {
  content.addEventListener("click", (event) => {
    const heading = event.target.closest("thead a");
    if (!heading || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    redraw(() => go(heading.hash));
  });
}

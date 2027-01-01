import { $, h } from "./dom.js";
import { mark, restore } from "./focus.js";

let box, from, queue, ordinary;

function slot(id, label, dismiss) {
  const live = h("div", { id, class: "sr", role: "status", "aria-atomic": "true" });
  box.after(live); // Only the visual banner collapses; its status is always in the tree.
  const banner = h("div", { class: "toast-notice", role: "group", "aria-label": label, hidden: true });
  box.append(banner);
  let timer, later;
  let timed = false;

  const focused = () => banner.contains(document.activeElement);
  function resume() {
    clearTimeout(timer);
    if (timed && !box.matches(":hover, :focus-within")) timer = setTimeout(close, 5000);
  }

  function flush() {
    if (later && !focused()) show(...later);
  }

  function close(run) {
    const hadFocus = focused();
    const place = from;
    timed = false;
    clearTimeout(timer);
    banner.hidden = true;
    banner.replaceChildren(); // Give back any action and the data it holds.
    box.hidden = !$(".toast-notice:not([hidden])", box);
    live.textContent = "";
    run?.();
    if (hadFocus && document.activeElement === document.body) {
      if (place && (!place.el.isConnected || place.el.checkVisibility())) restore(place);
      if (document.activeElement === document.body) ($("#view h1") || $("#main")).focus({ preventScroll: true });
    }
    flush();
  }

  function show(message, actions) {
    if (focused()) {
      later = [message, actions]; // Keep the control being used; only the latest notice waits.
      return;
    }
    later = undefined;
    const control = (label, run) => h("button", {
      type: "button", class: "btn", on: { click: () => close(run) },
    }, label);
    banner.replaceChildren(h("span", {}, message), ...actions.map(({ label, run }) => control(label, run)),
      ...(actions.length ? [control(dismiss)] : []));
    box.hidden = banner.hidden = false;
    const words = actions.length ? `${message} Available: ${actions.map(({ label }) => label).join(", ")}.` : message;
    if (words !== live.textContent) live.textContent = words;
    timed = !actions.length;
    resume();
  }

  banner.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    event.preventDefault();
    close();
  });
  box.addEventListener("pointerenter", resume);
  box.addEventListener("pointerleave", resume);
  box.addEventListener("focusin", resume);
  box.addEventListener("focusout", () => queueMicrotask(() => { flush(); resume(); }));
  return show;
}

function mount() {
  box = globalThis.document && $("#toast");
  if (!box) return;
  box.removeAttribute("role");
  // Keep Details clear of the notice that is showing, not its maximum height.
  new ResizeObserver(() => {
    const root = document.documentElement.style;
    const height = box.getBoundingClientRect().height;
    if (height) root.setProperty("--toast-height", `${height}px`);
    else root.removeProperty("--toast-height");
  }).observe(box, { box: "border-box" });
  box.addEventListener("focusin", ({ relatedTarget }) => {
    if (!box.contains(relatedTarget)) from = mark(relatedTarget);
  });
  box.addEventListener("focusout", () => queueMicrotask(() => {
    if (!box.contains(document.activeElement)) from = null;
  }));
  // Queue Undo has its own slot. Routine notices cannot replace that snapshot.
  queue = slot("queue-status", "Queue change", "Dismiss queue notice");
  ordinary = slot("toast-status", "Notice", "Dismiss notice");
}

// Mount the live regions before the first message in the viewer's existing shell.
mount();

/** A short notice, or an untimed notice with one or more {label, run} actions. */
export function toast(message, action, { queueUndo = false } = {}) {
  if (!box) mount();
  if (box) (queueUndo ? queue : ordinary)(message, [action].flat().filter(Boolean));
}

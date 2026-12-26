import { $, h } from "./dom.js";

let timer;

/** A short notice. action is {label, run}, such as Undo. */
export function toast(message, action) {
  const box = $("#toast");
  const hide = () => (box.hidden = true);
  const press = () => {
    hide();
    action.run();
  };
  box.replaceChildren(h("span", {}, message));
  if (action) box.append(h("button", { type: "button", class: "btn", on: { click: press } }, action.label));
  box.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(hide, action ? 9000 : 5000);
}

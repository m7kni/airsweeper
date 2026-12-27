import { $, h } from "./dom.js";

let timer;

/** A short notice. An action is {label, run}, such as Undo. */
export function toast(message, action) {
  const box = $("#toast");
  const hide = () => (box.hidden = true);
  const actions = [action].flat().filter(Boolean);
  const press = (run) => () => {
    hide();
    run();
  };
  box.replaceChildren(h("span", {}, message), ...actions.map(({ label, run }) =>
    h("button", { type: "button", class: "btn", on: { click: press(run) } }, label)));
  box.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(hide, actions.length ? 9000 : 5000);
}

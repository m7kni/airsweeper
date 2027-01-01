// Dialogs. Each one is named by its heading, closes on Escape and gives the focus back.
import { $, h } from "./dom.js";
import { mark, restore } from "./focus.js";
import { button, FieldError, fieldErrors } from "./parts.js";
import { toast } from "./toast.js";

let number = 0;
const boxes = new Set(); // what is open

/** Another page takes the place of the one under the dialogs, so they would act on the wrong one. */
export function closeDialogs() {
  for (const box of boxes) {
    box.close();
    box.remove(); // at once, because "close" comes later, and the focus then belongs to the new page
  }
}

function open(title, body, footer, { tag = "div", on } = {}) {
  const place = mark();
  const id = `dialog-${++number}`;
  const box = h("dialog", { "aria-labelledby": id });
  const close = () => box.close();
  // Only the Save button of edit() is a submit button, so Enter can never press Close or Cancel.
  box.append(h(tag, { on },
    h("div", { class: "dlg-h" }, h("h2", { id }, title), button("", close, { cls: "icon", icon: "x", aria: "Close" })),
    h("div", { class: "dlg-b" }, body),
    footer && h("div", { class: "dlg-f" }, footer(close))));
  box.addEventListener("close", () => {
    boxes.delete(box);
    if (!box.isConnected) return;
    box.remove();
    // The browser may already have returned focus and the user tabbed on before this event.
    if (!mark()) restore(place);
  });
  document.body.append(box);
  boxes.add(box);
  box.showModal();
  return box;
}

export const inform = (title, ...body) => open(title, body);

/**
 * A form to change something. Enter in a one-line box saves. onSave gets the values by name and may
 * return a promise. If it fails, the dialog stays open with the typed values and the reason.
 */
export function edit({ title, body, save = "Save", onSave }) {
  const problem = h("p", { class: "problem", role: "alert", hidden: true });
  const errors = fieldErrors(problem);
  const submit = h("button", { type: "submit", class: "btn main" }, save);
  let saving = false;
  const run = async (event) => {
    event.preventDefault();
    if (saving) return;
    const form = event.currentTarget;
    // Native disabling drops focus. Keep the button focusable and guard the form instead.
    saving = true;
    submit.setAttribute("aria-disabled", "true");
    try {
      errors.clear();
      await onSave(Object.fromEntries(new FormData(form)));
      box.close();
    } catch (error) {
      if (!box.open) {
        toast(`Not saved. ${error.message}`);
        return;
      }
      const fields = error instanceof FieldError ? new Set(error.fields.flatMap((name) => {
        const control = form.elements.namedItem(name);
        // A name may be absent or belong to a group of controls.
        return control?.focus ? [control] : Array.from(control ?? []);
      })) : [];
      errors.show(error.message, ...fields);
      const active = document.activeElement;
      if (active !== submit && box.contains(active)) return;
      for (const field of fields) {
        field.focus();
        if (document.activeElement === field) return;
      }
      if (active !== submit) submit.focus();
    } finally {
      saving = false;
      submit.removeAttribute("aria-disabled");
    }
  };
  const box = open(title, [body, problem], (close) => [button("Cancel", close), submit], { tag: "form", on: { submit: run, input: errors.edited } });
  const first = $("input:not([type=hidden]), textarea, select", box);
  (first || submit).focus();
  first?.select?.();
  return box;
}

/**
 * Ask before something that destroys work. action names what will happen, such as "Delete the rule".
 * Cancel has the focus, and Enter never runs the action unless its own button has the focus.
 */
export function confirm({ title, text, action, onConfirm }) {
  const run = async () => {
    go.disabled = true;
    try {
      await onConfirm();
    } catch (error) {
      toast(`Not done. ${error.message}`);
    }
    box.close();
  };
  const cancel = button("Cancel", () => box.close());
  const go = button(action, run, { cls: "danger" });
  const box = open(title, h("p", {}, text), () => [cancel, go]);
  cancel.focus();
  return box;
}

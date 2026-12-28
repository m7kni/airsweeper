import { download } from "../core/api.js";
import { h } from "../core/dom.js";
import { button } from "../core/parts.js";

/** Read the current selection at click time, including keyboard edits and cursor drags. */
export function cut(label, recording, guard, selection, signal) {
  const status = h("span", { class: "quiet small", role: "status" });
  const save = button(label, async () => {
    const range = selection();
    if (!range || range.low >= range.high || range.samples < 1) {
      status.textContent = "Choose a positive duration and channel width.";
      return;
    }
    save.disabled = true;
    status.textContent = "Preparing SigMF pair…";
    try {
      const frequency = Math.floor((range.low + range.high) / 2);
      const blob = await download(`/recordings/${encodeURIComponent(recording)}/cut.tar`,
        { ...range, frequency, guard: guard || undefined }, signal);
      const href = URL.createObjectURL(blob);
      h("a", { href, download: "cut.tar" }).click();
      setTimeout(() => URL.revokeObjectURL(href), 10000);
      status.textContent = `Download started: cut.tar (${blob.size.toLocaleString()} bytes)`;
    } catch (error) {
      if (!signal.aborted) status.textContent = error.message;
    } finally {
      save.disabled = false;
    }
  }, { cls: "small", icon: "down" });
  return h("div", { class: "acts" }, save, status);
}

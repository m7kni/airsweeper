import { link } from "../core/address.js";
import { send } from "../core/api.js";
import { h } from "../core/dom.js";
import { anchor, button, field } from "../core/parts.js";
import { go } from "../core/router.js";

export default {
  // The detail panel waits for its stored-media reply before offering measurement.
  applies: ({ items, clipAvailable }) => items?.length === 1 && clipAvailable !== false,
  label: () => "Measure and bookmark",
  run({ items: [{ key, rec }] }) {
    go(link("measure", { filters: { recording: rec, key } }));
  },
};

/** A new save always gets a fresh address, leaving shared links on their original settings. */
export function bookmarks({ id, note, views, locks }, valid) {
  const screen = views.length === 2 ? "compare" : "measure";
  const permanent = (bookmark) => link(screen, { filters: { bookmark } });
  const text = field("Bookmark note", { value: note, maxlength: 2000 });
  const status = h("span", { role: "status" });
  const save = button("Save bookmark", async () => {
    if (!valid()) {
      status.textContent = "Apply the settings, check the cursors and wait for the raw traces before saving.";
      return;
    }
    save.disabled = true;
    try {
      const saved = await send("POST", "/bookmarks", { views, locks, note: text.querySelector("input").value });
      if (save.isConnected) go(permanent(saved.id));
      else status.replaceChildren(anchor("Open saved bookmark", permanent(saved.id)));
    } catch (error) {
      status.textContent = error.message;
    } finally { save.disabled = false; }
  }, { cls: "main" });
  return h("div", { class: "acts ms-save" }, text, save, status,
    id && anchor("Permanent link", permanent(id)),
    id && views.map((one, index) => {
      const side = index ? "B" : "A";
      return h("a", { class: "btn small", download: true,
        href: `/api/v1/bookmarks/${encodeURIComponent(id)}/${side}/clip.sigmf-meta` }, `Saved ${side} · annotated SigMF metadata`);
    }));
}

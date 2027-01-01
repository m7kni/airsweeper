// Tag the selected rows, or every match of the list as it was shown.
import { get } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { apply, publicItem, put } from "../core/editing.js";
import { count } from "../core/format.js";
import { button, field } from "../core/parts.js";
import { describe, question } from "../core/results.js";
import { address } from "../core/router.js";
import { command } from "../core/shortcuts.js";
import { toast } from "../core/toast.js";

const words = (n) => `${count(n)} ${n === 1 ? "item" : "items"}`;
let freezing = false;

function filtersInUse(filters) {
  const list = Object.entries(filters).flatMap(([name, values]) => [values].flat().map((value) =>
    h("li", {}, name === "q" ? `Search: ${value}` : describe(name, value))));
  return [h("p", {}, "Filters in use"), list.length ? h("ul", {}, list) : h("p", { class: "quiet" }, "No filters set.")];
}

async function removeTag(target, n, filters) {
  const start = location.hash;
  freezing = true;
  try {
    const { tags, writable } = await get("/edits/tags");
    if (start !== location.hash) return;
    if (!writable) return toast("This viewer is read only.");
    if (!tags.length) return toast("There are no tags to remove.");
    if (target.items) {
      const { selection } = await put("/edits/selection", target);
      target = { selection };
    }
    if (start !== location.hash || document.querySelector("dialog[open]")) return;
    const progress = h("div", { role: "status", class: "quiet" });
    edit({
      title: "Remove a tag",
      body: [h("p", {}, `Only these ${words(n)} will be checked. Tags added by rules stay.`),
        filters && filtersInUse(filters),
        field("Tag", { name: "tag", required: true, options: [["", "Choose a tag"], ...tags.map(({ name }) => [name, name])] }),
        progress],
      save: "Remove tag",
      onSave: ({ tag }) => {
        progress.textContent = `0 of ${count(n)} checked`;
        return apply({ kind: "tag", tag, value: null, ...target }, progress);
      },
    });
  } catch (error) {
    if (start === location.hash) toast(error.message);
  } finally {
    freezing = false;
  }
}

async function run({ items, address, marker, freeze }, fromList = false) {
  if (freezing) return;
  const many = !items || items.length > 1;
  let target = { items: items?.map(publicItem) };
  let n = items?.length;
  if (many) {
    const start = location.hash;
    freezing = true;
    try {
      const { selection, items: frozen } = await (items
        ? put("/edits/selection", target)
        : put(freeze || "/search/freeze", { ...question(address.filters), marker }));
      if (start !== location.hash) return;
      if (!frozen) { toast("No matching items are left to tag."); return; }
      target = { selection };
      n = frozen;
    } catch (error) {
      toast(error.message);
      return;
    } finally {
      freezing = false;
    }
  }
  // Freezing a conversation query includes calls that did not themselves match. Ask for an
  // explicit selection of cards before offering removal there; never switch the freeze endpoint.
  const fromBrowse = fromList && ["search", "calls", "messages"].includes(address.screen);
  const canRemove = fromBrowse && (items || (marker && freeze === "/search/freeze"));
  let adding = false;
  const progress = h("div", { role: "status", class: "quiet" });
  const dialog = edit({
    title: many ? `Tag ${words(n)}` : "Add a tag",
    body: [
      many && [h("p", {}, `Only these ${words(n)} will change.`), filtersInUse(address.filters)],
      // A pattern counts Unicode code points like the API. maxlength can cut a paste short.
      field("Tag", { name: "tag", required: true, pattern: ".{1,120}", hint: "Up to 120 characters." }),
      canRemove && button("Remove a tag", () => {
        if (adding) return;
        const start = location.hash;
        dialog.addEventListener("close", () => {
          if (start === location.hash) removeTag(target, n, !items && address.filters);
        }, { once: true });
        dialog.close();
      }, { cls: "small" }),
      fromBrowse && !canRemove && h("p", { class: "quiet" }, "Select rows to remove a tag."),
      progress,
    ],
    save: "Add tag",
    onSave: async ({ tag }) => {
      adding = true;
      if (many) progress.textContent = `0 of ${count(n)} checked`;
      try { await apply({ kind: "tag", tag, value: true, ...target }, progress); }
      finally { adding = false; }
    },
  });
}

command("tag", () => {
  const at = address();
  if (at.item) run({ items: [at.item], address: at });
});

export default {
  icon: "tag",
  applies: ({ items, marker }) => Boolean(items?.length || marker),
  label: ({ count }) => count === 1 ? "Tag" : count === null ? "Tag all matches" : `Tag ${words(count)}`,
  run: (target) => run(target, true),
};

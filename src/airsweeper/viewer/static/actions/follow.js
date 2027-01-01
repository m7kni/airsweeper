// The owner chooses a name before anything is saved. Keep the whole filter,
// including any time range, just as Search saw it.
import { link } from "../core/address.js";
import { send } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { field } from "../core/parts.js";
import { question } from "../core/results.js";
import { go } from "../core/router.js";

export function follow({ filters, name = "" }, conversations = false) {
  edit({
    title: "Follow these filters",
    body: field("Name", { name: "name", value: name, required: true, maxlength: 120,
      hint: (conversations ? "Follow individual calls that match, not all calls in their conversations. " : "") +
        "Keep all current filters, including dates. Find new matches under Following on Home." }),
    save: "Follow",
    onSave: async (values) => {
      const { id } = await send("POST", "/follows", { ...question(filters), ...values });
      go(link("following", { filters: { id } }));
    },
  });
}

export default {
  label: () => "Follow",
  applies: ({ items, address }) => items === null && ["search", "identity", "calls", "messages"].includes(address.screen) &&
    !address.filters.mode?.includes("meaning") && Object.keys(address.filters).length > 0,
  run: ({ address, freeze }) => follow(address, freeze === "/calls/conversations/freeze"),
};

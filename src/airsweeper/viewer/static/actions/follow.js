// The owner chooses a name before anything is saved. Keep the whole filter,
// including any time range, just as Search saw it.
import { link } from "../core/address.js";
import { send } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { field } from "../core/parts.js";
import { question } from "../core/results.js";
import { go } from "../core/router.js";

export function follow({ filters, name = "" }) {
  edit({
    title: "Follow these filters",
    body: field("Name", { name: "name", value: name, required: true, maxlength: 120,
      hint: "Keep all current filters, including dates. Find new matches under Following on Home." }),
    save: "Follow",
    onSave: async (values) => {
      const { id } = await send("POST", "/follows", { ...question(filters), ...values });
      go(link("following", { filters: { id } }));
    },
  });
}

export default {
  label: () => "Follow",
  applies: ({ items, address }) => !items && ["search", "identity", "calls"].includes(address.screen) && Object.keys(address.filters).length > 0,
  run: ({ address }) => follow(address),
};

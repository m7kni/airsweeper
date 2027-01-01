import { link } from "../core/address.js";
import { go } from "../core/router.js";

export default {
  label: () => "Make a rule",
  applies: ({ items, address }) => items === null && ["search", "calls", "messages"].includes(address.screen) && !address.filters.mode?.includes("meaning"),
  // Use the list's effective filters, including the fixed Calls and Messages scopes.
  run: ({ address }) => go(link("rules", { filters: address.filters, tab: "new" })),
};

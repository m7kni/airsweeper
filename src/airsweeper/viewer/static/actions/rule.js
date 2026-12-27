import { link } from "../core/address.js";
import { go } from "../core/router.js";

export default {
  label: () => "Make a rule",
  applies: ({ items, address }) => items === null && address.screen === "search" && !address.filters.mode?.includes("meaning"),
  run: ({ address }) => go(link("rules", { filters: address.filters, tab: "new" })),
};

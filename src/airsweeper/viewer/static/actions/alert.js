// Search keeps its shortcut above the results, even with no matches.
import { link } from "../core/address.js";
import { go } from "../core/router.js";

export default {
  label: () => "Create alert",
  applies: ({ items, address }) => items === null && ["calls", "messages", "identity", "packets"].includes(address.screen),
  run: ({ address }) => go(link("alerts", { tab: "new", filters: address.filters })),
};

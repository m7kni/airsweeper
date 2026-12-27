// Put calls at the end of the queue of the player.
import { add } from "../core/player.js";

// Nothing on these screens is a call.
const NO_CALLS = ["messages", "devices", "packets", "pictures", "unknown"];

export default {
  icon: "plus",
  label: ({ items, address }) => (items.length === 1 ? "Add to queue" : `Queue ${items.length} ${address.screen === "calls" ? "calls" : "items"}`),
  // Every match of a search can be very many calls, so they are selected first.
  applies: ({ items, address, playable }) => playable ?? (Boolean(items) && !NO_CALLS.includes(address.screen)),
  run: ({ items }) => add(items),
};

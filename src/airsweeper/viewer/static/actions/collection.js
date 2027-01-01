// Only explicit selections: a changing query is not an ordered list of evidence.
import { addToBook } from "../core/collections.js";
import { publicItem } from "../core/editing.js";

export default {
  applies: ({ items, address }) => ["search", "calls", "messages"].includes(address?.screen) && Boolean(items?.length),
  label: () => "Add selected to collection",
  run: ({ items }) => addToBook(items.map(publicItem)),
};

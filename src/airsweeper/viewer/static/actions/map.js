import { link } from "../core/address.js";
import { go } from "../core/router.js";

/** Keep every search filter and narrow it to checked reports. */
export function positionFilters(filters) {
  return { ...filters, has: [...new Set([].concat(filters.has || [], "position"))] };
}

export default {
  label: () => "Map",
  icon: "map",
  // A set of individually checked rows is not the result filter.
  applies: ({ items }) => items === null,
  run: ({ address }) => go(link("map", { filters: positionFilters(address.filters) })),
};

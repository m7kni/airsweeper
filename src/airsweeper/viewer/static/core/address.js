// The address after "#" holds the screen, every filter, the sort, the tab and the open item.
// link() is the only place that writes one, and parse() the only place that reads one.
//
//   link("search", {filters: {kind: ["message"], check: "failed"}, sort: "-t"})
//   -> "#/search?kind=message&check=failed&sort=-t"
//
// A filter is a string, a number, true, false or a list of those. parse() always gives a list of
// strings. An empty string, an empty list, null and undefined mean "not set". Anything else is an
// error, because a filter that is dropped in silence selects the wrong items.
const RESERVED = ["tab", "sort", "item", "rec"];

/** Filters as query parameters, for a link or an API request. */
export function encode(filters = {}) {
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries(filters)) {
    for (const one of Array.isArray(value) ? value : [value]) {
      if (one === undefined || one === null || one === "") continue;
      if (!["string", "number", "boolean"].includes(typeof one) || Number.isNaN(one)) {
        throw new TypeError(`the filter "${name}" has a value that a link cannot hold`);
      }
      params.append(name, one);
    }
  }
  return params;
}

/** item is {key, rec}. rec, the recording, is needed when one key exists in two recordings. */
export function link(screen, { filters = {}, tab, sort, item } = {}) {
  const taken = Object.keys(filters).find((name) => RESERVED.includes(name));
  if (taken) throw new TypeError(`a filter cannot be called "${taken}"`);
  const params = encode(filters);
  for (const [name, value] of Object.entries({ tab, sort, item: item?.key, rec: item?.rec })) {
    if (value) params.append(name, value);
  }
  const query = params.toString();
  return `#/${encodeURIComponent(screen)}${query ? `?${query}` : ""}`;
}

/** An old empty saved search means the ordinary newest results, not the fresh decoded view. */
export function savedSearchLink(saved) {
  const href = link("search", saved);
  return href === link("search") ? link("search", { sort: "newest" }) : href;
}

export function parse(hash) {
  const [, path, query] = /^#?\/?([^?]*)\??(.*)$/s.exec(hash);
  const params = new URLSearchParams(query);
  const filters = Object.create(null); // a filter may be called "constructor"
  for (const [name, value] of params) {
    if (value && !RESERVED.includes(name)) (filters[name] ??= []).push(value);
  }
  let screen = path || "home";
  try {
    screen = decodeURIComponent(screen);
  } catch {
    // Not one of our links. It will not match a screen.
  }
  const key = params.get("item");
  return {
    screen,
    filters,
    tab: params.get("tab") || undefined,
    sort: params.get("sort") || undefined,
    item: key ? { key, rec: params.get("rec") || undefined } : undefined,
  };
}

/** The same address with some parts changed. Filters that are not named stay as they are. */
export const change = (address, { filters, ...rest }) => ({
  ...address,
  ...rest,
  filters: Object.assign(Object.create(null), address.filters, filters),
});

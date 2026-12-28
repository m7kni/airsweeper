// Only names chosen by the owner can appear without the qualification.
import { link } from "./address.js";
import { get } from "./api.js";
import { h } from "./dom.js";
import { mhz } from "./format.js";
import { schemeName } from "./names.js";
import { anchor } from "./parts.js";

export const path = "/edits/suggestions";
export const possible = (name) => `Possibly ${name || "a withheld listing"}`;

export function target(subject) {
  const [scheme, network, value] = subject.split(":").map(decodeURIComponent);
  if (scheme === "channel") return {
    label: `${mhz(value)} · ${network}`,
    href: link("search", { filters: { type: network, freq: value, routine: "yes" } }),
  };
  return {
    label: [value, schemeName(scheme), network].filter(Boolean).join(" · "),
    href: link("identity", { filters: { id: subject } }),
  };
}

const review = (one) => anchor(possible(one.possible),
  link("tags", { tab: "names", filters: { review: one.subject } }), { cls: "" });

/** Look up all the item's identities and its exact tuning in one request. */
export function beside(found, { signal, load }) {
  const box = h("div");
  const match = found.identities.map((who) => who.id);
  const protocol = found.source?.find((part) => part.name === "type")?.value;
  const hz = found.heard?.find((part) => part.name === "freq_hz")?.value;
  if (protocol && hz) match.push(`channel:${encodeURIComponent(protocol)}:${hz}`);
  if (!match.length) return null;
  const reply = load ? load(path, { match }) : get(path, { match }, signal);
  reply.then(({ suggestions = [] }) => {
    if (signal?.aborted) return;
    for (const one of suggestions) {
      if (one.name && !one.subject.startsWith("channel:")) continue; // already beside the identity
      box.append(h("p", {}, h("span", { class: "quiet small" }, target(one.subject).label, " · "),
        one.name || review(one)));
    }
  }).catch((error) => {
    if (!signal?.aborted) box.append(h("p", { class: "quiet" }, "Suggestions could not be checked. ", error.message));
  });
  return box;
}

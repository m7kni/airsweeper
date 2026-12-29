// What the item is, who it is from and what it says.
import { link } from "../core/address.js";
import { h } from "../core/dom.js";
import { roleHeading, schemeName, statusName } from "../core/names.js";
import { anchor, button, exactIdentity, note } from "../core/parts.js";
import { openItem } from "../core/router.js";
import { date, full, time } from "../core/time.js";
import { compare } from "./shared/readings.js";
import { about, line, lines, show, words } from "./shared/item.js";

const KINDS = { __proto__: null, call: ["Call", "call"], message: ["Message", "msg"], frame: ["Control frame", "packet"], signal: ["Signal", "q"] };
const FROM = ["sender", "source", "device"];
const LONG = 90;

const PARTIAL = {
  __proto__: null,
  check_failed: "The payload check failed.",
  repeat_only: "Repeated copies agree, but there was no payload check.",
  no_check: "This message has no payload check.",
  truncated: "Too little was received to check the payload.",
};

function partial({ reason, corrected, fields }) {
  return note(h("strong", {}, "Partial decode. "), PARTIAL[reason],
    corrected !== undefined && ` Corrections: ${corrected}.`,
    fields ? ` Readable but unverified: ${fields.join(", ")}.` : " All fields are uncertain.");
}

const called = (who) => who.name || who.value;
const role = (who) => roleHeading(who.role, who.scheme);

function heading({ kind, type, identities, texts, heard }) {
  const text = texts.find((one) => one.text);
  if (text) return text.text.length > LONG ? `${text.text.slice(0, LONG)}…` : text.text;
  const from = identities.find((who) => FROM.includes(who.role));
  const to = identities.find((who) => !FROM.includes(who.role));
  if (from && to) return `${called(from)} to ${called(to)}`;
  if (from || to) return called(from || to);
  const at = time(heard[0].value);
  const channel = heard.find((part) => part.as === "mhz");
  if (kind === "call" && channel) return `${type} at ${at} on ${words(channel)}`;
  return `${KINDS[kind]?.[0] || kind} at ${at}`;
}

// The three reasons in listen_fill.sql say nothing about the payload check.
const WHY = {
  __proto__: null,
  named: "The signal type was identified.",
  structured: "A symbol rate, sync word or frame layout was found.",
  strong: "The signal stood out above the noise.",
};

function explain({ name, value }) {
  if (name === "evidence") return WHY[value];
  if (name === "radio" && value === "import") return "Imported recording";
}

function choose(item, { items }) {
  const to = (one) => () => openItem({ key: one.key, rec: one.recording });
  return [h("p", {}, "This key is in more than one recording. Choose one."),
    h("ul", { class: "plain" }, items.map((one) =>
      h("li", {}, button(`${date(one.t)}, ${time(one.t)}, ${one.receiver || "receiver not known"}`, to(one), { cls: "link" }))))];
}

const plain = (value) => (value === null ? h("span", { class: "quiet" }, "nothing stored") : typeof value.hidden === "string" ? h("span", { class: "quiet" }, value.hidden) : typeof value === "object" ? h("code", {}, JSON.stringify(value)) : words({ value }));

const corrected = (list, call) => [
  h("h3", {}, "Your corrections"),
  h("table", { class: "corrected" },
    h("thead", {}, h("tr", {}, ["Field", "The decoder said", "Corrected to"].map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, list.map((one) => h("tr", {}, h("th", { scope: "row" }, one.label),
      h("td", {}, call && ["status", "field.status"].includes(one.field) && typeof one.original === "string" ? statusName(one.original) : plain(one.original)), h("td", { "data-tip": `Changed ${full(one.at)}` }, plain(one.corrected)))))),
];

const said = (one, _, readings) => h("div", { class: "said" },
  one.model && h("p", { class: "quiet small" }, `${one.model}, version ${one.version}${one.language ? `, ${one.language}` : ""}`),
  h("p", {}, compare(readings.find((other) => other !== one && other.state === "done")?.text, one.text) ?? (one.state === "failed" ? `This model failed: ${one.failure}` : "This model heard no speech.")));

const people = (list) => h("dl", {}, list.map((who) => {
  const more = [who.name && who.value, schemeName(who.scheme)].filter(Boolean).join(", ");
  return line(role(who), show({ label: role(who), value: called(who), find: who.find }), h("small", { class: "quiet" }, ` ${more}`));
}));

export default {
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found) return h("div", {}, choose(item, await ctx.load(`/items/${encodeURIComponent(item.key)}`, { recording: item.rec })));
    const { kind, encrypted, texts, transcripts, corrections, identities } = found;
    ctx.head({
      icon: encrypted ? "lock" : KINDS[kind]?.[1] || "q", dashed: kind === "signal",
      type: found.type, title: found.unconfirmed ? "Unconfirmed sensor report" : heading(found),
    });
    return h("div", {},
      found.unconfirmed && note("A short check alone cannot confirm this reading. It does not count as a checked result."),
      kind === "call" && h("h3", {}, "This call"),
      found.moved && note("A newer decoder gave this item a new key. This is where it is now."),
      found.partial_decode && partial(found.partial_decode),
      encrypted && note(found.reason),
      found.partial_decode && found.fields.length > 0 && lines(found.fields),
      h("div", { class: "acts" }, anchor("See the signal",
        link("workbench", { filters: { recording: found.recording, key: found.key } }), { cls: "btn small", icon: "wave" }),
        !found.partial_decode && anchor("Create alert from item", link("alerts", { tab: "source", filters: { key: found.key, recording: found.recording } }),
          { cls: "btn small", icon: "bell" })),
      // A short text is the heading already.
      texts.filter((one, i) => i > 0 || one.hidden || one.text.length > LONG || one.text.includes("\n")).map((one) => h("p", { class: one.hidden ? "quiet" : "text" }, one.hidden || one.text)),
      // The conversation above shows the words of a call. Here is what each of several models heard.
      transcripts.length > (kind === "call" ? 1 : 0) && [h("h3", {}, "What was said"), h("p", { class: "quiet small" }, "Automatic, and may contain mistakes."), transcripts.map(said)],
      corrections.length > 0 && corrected(corrections, kind === "call"),
      identities.length > 0 && people(identities),
      lines([...found.heard, ...found.call, ...found.signal],
        (part) => part.name === "status" && found.call.includes(part) ? statusName(part.value) : explain(part),
        identities.map((who) => h("li", {}, role(who), " ", exactIdentity(who.id, who.scheme), " ", h("code", {}, `role:${who.role}`)))),
      found.copies?.length > 0 && [h("h3", {}, "Copies at other tunings"),
        h("ul", { class: "plain" }, found.copies.map(({ key, recording, freq_hz, snr_db, favourite, note, tags }) => {
          const label = [words({ value: freq_hz, as: "mhz" }), snr_db !== null && `${snr_db} dB`,
            favourite && "Favourite", note && "Note", ...tags].filter(Boolean).join(" · ");
          return h("li", {}, button(label, () => openItem({ key, rec: recording }), { cls: "link value" }));
        }))],
      found.readings.length > 0 && [h("h3", {}, "Readings"), lines(found.readings)],
      found.position.length > 0 && [h("h3", {}, "Position"), lines(found.position)]);
  },
};

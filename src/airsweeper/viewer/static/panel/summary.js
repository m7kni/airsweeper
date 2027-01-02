// What the item is, who it is from and what it says.
import { openPair } from "../actions/compare.js";
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { inform } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { copyText } from "../core/hex-inspector.js";
import { roleHeading, statusName } from "../core/names.js";
import { anchor, button, exactIdentity, note, protectionBadge } from "../core/parts.js";
import { channelWho, registerLookup } from "../core/suggestions.js";
import { openItem } from "../core/router.js";
import { date, full, time } from "../core/time.js";
import { toast } from "../core/toast.js";
import { compare } from "./shared/readings.js";
import { about, callObservationParts, callParts, lines, words } from "./shared/item.js";

const KINDS = { __proto__: null, call: ["Call", "call"], message: ["Message", "msg"], frame: ["Control frame", "packet"], signal: ["Signal", "q"] };
const FROM = ["sender", "source", "device"];
const LONG = 90;
const PROTOCOL_FIELDS = {
  __proto__: null,
  pocsag: [["address", "Address"], ["function", "Function"], ["speed", "Speed"]],
  flex: [["address", "Address"], ["service", "Service"], ["speed", "Speed"]],
  ermes: [["country_code", "Country"], ["operator_code", "Operator"], ["paging_area", "Paging area"], ["zone", "Zone"]],
  tetra: [["source", "From"], ["destination", "To"], ["type", "Type"]],
  dmr: [["source", "From"], ["destination", "To"], ["type", "Type"]],
  "dmr-data": [["source", "From"], ["destination", "To"], ["type", "Type"]],
  meshtastic: [["source", "From"], ["destination", "To"], ["portnum", "Port"], ["hop_limit", "Hops"]],
  meshcore: [["source", "From"], ["destination", "To"], ["route_type", "Route"], ["payload_type", "Type"]],
  aprs: [["source", "From"], ["destination", "To"], ["type", "Type"]],
  acars: [["label", "Label"], ["mode", "Mode"], ["block_id", "Block"]],
  navtex: [["b1_station", "Station"], ["b2_subject", "Subject"], ["serial", "Serial"]],
  ramses2: [["opcode", "Opcode"], ["addresses", "Addresses"], ["variant", "Variant"]],
  zwave: [["home", "Home"], ["source", "Source"], ["destination", "Destination"], ["command_class", "Class"]],
  "knx-rf": [["source", "From"], ["destination", "To"], ["apci", "APCI"]],
  enocean: [["eep", "EEP"], ["rorg", "RORG"], ["sender", "Sender"]],
  e9ca: [["subtype", "Subtype"], ["counter", "Counter"], ["key_source", "Key"]],
  x3d: [["action", "Action"], ["id", "ID"], ["model", "Model"]],
  sigfox: [["device", "Device"], ["sequence", "Sequence"], ["frame_class", "Class"]],
  "mains-energy": [["device_type", "Device"], ["voltage_v", "Voltage"], ["frequency_hz", "Frequency"]],
  wmbus: [["manufacturer", "Manufacturer"], ["medium", "Medium"], ["address", "Address"]],
  "wize-ld1200": [["length", "Length"]],
  "ble-adv": [["pdu_type", "PDU"], ["adva", "Address"], ["local_name", "Name"], ["tx_power_dbm", "Power"]],
  "sensor-rtl433": [["model", "Model"], ["id", "ID"], ["status", "Status"]],
  "tyre-rtl433": [["model", "Model"], ["id", "ID"], ["status", "Status"]],
  dect: [["rfpi", "RFPI"], ["ari_class", "Class"], ["arc", "ARC"]],
  ieee802154: [["protocol", "Protocol"], ["network_name", "Network"], ["update_id", "Update"]],
  "inmarsat-c": [["satellite", "Satellite"], ["station", "Station"], ["variant", "Variant"], ["network_version", "Network"]],
  "inmarsat-aero-1200": [["signal_units", "Signal units"], ["variant", "Variant"]],
  iridium: [["sv_id", "Satellite"], ["beam_id", "Beam"], ["slot", "Slot"], ["variant", "Variant"]],
  orbcomm: [["variant", "Variant"], ["channel_hz", "Channel"], ["list_index", "List"]],
  "sat-telemetry": [["octets", "Octets"], ["type", "Type"]],
  dab: [["eid", "Ensemble"], ["ensemble_label", "Name"], ["service_labels", "Services"]],
  rds: [["pi", "Programme"], ["ps", "Service"], ["pty", "Type"], ["station", "Station"]],
  gsm: [["mcc", "MCC"], ["mnc", "MNC"], ["lac", "LAC"], ["cell_id", "Cell"]],
  lte: [["pci", "PCI"], ["plmn", "PLMN"], ["tac", "TAC"], ["cell_id", "Cell"]],
  nr: [["pci", "PCI"], ["plmn", "PLMN"], ["tac", "TAC"], ["cell_id", "Cell"]],
};
const TEXT_PROTOCOLS = new Set(["pocsag", "flex", "ermes", "tetra", "dmr", "dmr-data", "meshtastic", "meshcore", "aprs", "acars", "navtex", "inmarsat-c", "inmarsat-aero-1200", "rds", "dab"]);
// Mirrors refresh/devices.py METERS and its wmbus meter scheme.
const METER_PROTOCOLS = new Set(["mbus-2400", "mbus-n-b", "wmbus", "wmbus-c", "wmbus-t", "wize-ld1200"]);
const NUMBER = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

function protocolOf(found) {
  return found.source?.find((part) => part.name === "type")?.value;
}

function meterDevice(found, device) {
  return Boolean(device) && (device.scheme === "wmbus" || METER_PROTOCOLS.has(protocolOf(found)));
}

/** Decoder fields that the protocol card takes out of the ordinary fields list. */
export function protocolParts(found, fields) {
  const wanted = PROTOCOL_FIELDS[protocolOf(found)];
  if (!wanted) return [];
  const byName = new Map(fields.map((part) => [part.name, part]));
  const limit = TEXT_PROTOCOLS.has(protocolOf(found)) ? 3 : 4;
  const chosen = [];
  for (const [name] of wanted) {
    const part = byName.get(name);
    if (part && !part.hidden) {
      chosen.push(part);
      if (chosen.length >= limit) break;
    }
  }
  return chosen;
}

function protocolText(found) {
  if (!TEXT_PROTOCOLS.has(protocolOf(found)) || found.encrypted) return null;
  const text = found.texts?.find((one) => one.text)?.text?.trim();
  if (!text) return null;
  return text.length > LONG ? `${text.slice(0, LONG)}…` : text;
}

function readingCard(part) {
  if (part.hidden) return h("li", { class: "card" }, h("dl", {}, h("div", {}, h("dt", {}, part.label), h("dd", {}, h("span", { class: "quiet" }, part.hidden)))));
  const exact = words(part);
  const value = Number(part.value);
  const shown = Number.isFinite(value) ? NUMBER.format(value) : String(part.value);
  const text = part.unit ? `${shown} ${part.unit}` : shown;
  return h("li", { class: "card" }, h("dl", {}, h("div", {},
    h("dt", {}, part.label),
    h("dd", {}, text, text !== exact && h("span", { class: "quiet small" }, ` (${exact})`)))));
}

const PREVIOUS_PAGES = 20; // A page can be empty while the search is still running.
const PRIMARY_ROLES = ["device", "sender", "source", "address-0", "address-1", "address-2"];
const PRIMARY_ORDER = new Map(PRIMARY_ROLES.map((name, index) => [name, index]));
const primaryRank = (role) => PRIMARY_ORDER.get(role) ?? 9;
const textOrder = (a, b) => (String(a) < String(b) ? -1 : String(a) > String(b) ? 1 : 0);

function primaryIdentity(identities) {
  return [...identities]
    .filter((who) => who && !who.hidden && who.id)
    .sort((a, b) => primaryRank(a.role) - primaryRank(b.role)
      || textOrder(a.scheme, b.scheme) || textOrder(a.value, b.value))[0];
}

/** The nearest earlier item for this device or frequency, following empty search pages. */
export async function findPrevious(found, signal) {
  const protocol = found.source?.find((part) => part.name === "type")?.value;
  const at = found.heard.find((part) => part.name === "t")?.value;
  const hzValue = Number(found.heard.find((part) => part.name === "freq_hz")?.value);
  const primary = primaryIdentity(found.identities || []);
  const currentParty = primary
    ? (primary.scheme && primary.value !== undefined ? `${primary.scheme}::${primary.value}` : primary.id)
    : null;
  if (!at || !protocol) return { error: "This item has no time or protocol to compare." };
  const filter = { to: at, routine: true };
  if (primary) {
    filter.identities = [{ id: primary.id }];
    if (primary.role) filter.roles = PRIMARY_ORDER.has(primary.role) ? [...PRIMARY_ROLES] : [primary.role];
  } else if (Number.isFinite(hzValue)) {
    filter.types = [protocol];
    filter.frequencies = [{ hz: hzValue, tolerance: 0 }];
  } else {
    return { error: "This item has no device or frequency to compare." };
  }
  let after;
  for (let page = 0; page < PREVIOUS_PAGES; page += 1) {
    if (signal?.aborted) return { cancelled: true };
    const ask = { filter: JSON.stringify(filter), sort: "newest", limit: 5 };
    if (after) ask.after = after;
    const reply = await get("/search", ask, signal);
    if (signal?.aborted) return { cancelled: true };
    const previous = reply.items.find((row) =>
      !(row.key === found.key && row.recording === found.recording)
      && (!primary || row.primary_party === currentParty));
    if (previous) return { item: previous };
    if (!reply.after) return { complete: true };
    after = reply.after;
  }
  return { bounded: true };
}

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

async function copyLink(found) {
  const href = new URL(link(found.kind === "call" ? "calls" : "search", {
    item: { key: found.key, rec: found.recording },
  }), location.href).href;
  try {
    await navigator.clipboard.writeText(href);
    toast("Permalink copied.");
  } catch {
    const input = h("input", { value: href, readonly: true, "aria-label": "Permalink" });
    inform("Copy permalink", h("p", {}, "Select and copy this link to the item."), input);
    input.focus();
    input.select();
  }
}

export default {
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found) return h("div", {}, choose(item, await ctx.load(`/items/${encodeURIComponent(item.key)}`, { recording: item.rec })));
    const { kind, encrypted, texts, transcripts, corrections, identities } = found;
    const { facts, fields, readings } = callParts(found);
    const chosen = protocolParts(found, fields);
    const preview = protocolText(found);
    const device = identities.find((who) => PRIMARY_ROLES.includes(who.role))
      || (readings.length > 0 ? identities[0] : undefined);
    const hz = Number(found.heard.find((part) => part.name === "freq_hz")?.value);
    const type = found.source.find((part) => part.name === "type")?.value;
    ctx.moreActions(button("Copy permalink", () => copyLink(found), { cls: "small" }));
    const comparePrevious = async () => {
      try {
        const result = await findPrevious(found, ctx.signal);
        if (result.cancelled) return;
        if (result.error) {
          toast(result.error);
          return;
        }
        if (result.item) {
          openPair({ key: result.item.key, rec: result.item.recording }, { key: found.key, rec: found.recording }, "packet");
          return;
        }
        if (result.bounded) toast("The search did not reach an earlier item. Try again.");
        else toast("No earlier item was found for this device.");
      } catch (error) {
        if (!ctx.signal.aborted) toast(error.message);
      }
    };
    const tier = protectionBadge(found.protection || (encrypted ? "encrypted" : "clear"), {
      headerOnly: found.header_only, keySource: found.key_source, detail: true,
    });
    const targets = [];
    // registerLookup resolves the saved channel name before askName so guarded writes carry was.
    if (type && Number.isInteger(hz) && hz > 0 && hz <= 6e9) targets.push({ who: channelWho(type, hz), label: "channel" });
    const group = identities.find((who) => String(who.scheme || "").endsWith("-group"));
    if (group) targets.push({ who: group, label: "talkgroup" });
    else if (!targets.length && identities[0]) targets.push({ who: identities[0], label: "identity" });
    ctx.head({
      icon: encrypted ? "lock" : found.protection === "default_key" ? "key" : KINDS[kind]?.[1] || "q", dashed: kind === "signal",
      type: found.type, title: found.unconfirmed ? "Unconfirmed sensor report" : heading(found),
    });
    const body = h("div", {},
      found.unconfirmed && note("A short check alone cannot confirm this reading. It does not count as a checked result."),
      kind === "call" && h("h3", {}, "This call"),
      found.moved && note("A newer decoder gave this item a new key. This is where it is now."),
      tier && h("div", { class: "acts" }, tier),
      found.partial_decode && partial(found.partial_decode),
      encrypted && note(found.reason),
      (chosen.length > 0 || preview) && h("section", { class: "card", "aria-label": "Protocol summary" },
        chosen.length > 0 && lines(chosen),
        preview && h("p", { class: "text" }, preview)),
      lines(facts),
      kind === "call" && lines(callObservationParts(found.call_observation)),
      found.partial_decode && fields.length > 0 && lines(fields),
      h("div", { class: "acts" }, button("Compare with previous", comparePrevious, { cls: "small", icon: "packet" }),
        anchor("See the signal",
        link("workbench", { filters: { recording: found.recording, key: found.key } }), { cls: "btn small", icon: "wave" }),
        hz > 0 && anchor("Tune live", link("live", { filters: { hz } }), { cls: "btn small" }),
        targets.length > 0 && button("Register lookup", () => registerLookup({ hz, type, targets, signal: ctx.signal }), { cls: "small" }),
        !found.partial_decode && anchor("Create alert from item", link("alerts", { tab: "source", filters: { key: found.key, recording: found.recording } }),
          { cls: "btn small", icon: "bell" })),
      // A short text is the heading already.
      texts.filter((one, i) => i > 0 || one.hidden || one.text.length > LONG || one.text.includes("\n")).map((one) => h("p", { class: one.hidden ? "quiet" : "text" }, one.hidden || one.text)),
      // The conversation above shows the words of a call. Here is what each of several models heard.
      transcripts.length > (kind === "call" ? 1 : 0) && [h("h3", {}, "What was said"), h("p", { class: "quiet small" }, "Automatic, and may contain mistakes."), transcripts.map(said)],
      corrections.length > 0 && corrected(corrections, kind === "call"),
      lines([...found.heard, ...found.call, ...found.signal],
        (part) => part.name === "status" && found.call.includes(part) ? statusName(part.value) : explain(part),
        identities.map((who) => h("li", {}, role(who), " ", exactIdentity(who.id, who.scheme), " ", h("code", {}, `role:${who.role}`)))),
      found.copies?.length > 0 && [h("h3", {}, "Copies at other tunings"),
        h("ul", { class: "plain" }, found.copies.map(({ key, recording, freq_hz, snr_db, favourite, note, tags }) => {
          const label = [words({ value: freq_hz, as: "mhz" }), snr_db !== null && `${snr_db} dB`,
            favourite && "Favourite", note && "Note", ...tags].filter(Boolean).join(" · ");
          return h("li", {}, button(label, () => openItem({ key, rec: recording }), { cls: "link value" }));
        }))],
      readings.length > 0 && [h("h3", {}, "Readings"),
        device && anchor("Open device chart", link("devices", { tab: meterDevice(found, device) ? "meters" : undefined, filters: { device: device.id } }), { cls: "btn small" }),
        h("ul", { class: "cards", "aria-label": "Readings" }, readings.map(readingCard))],
      found.position.length > 0 && [h("h3", {}, "Position"), lines(found.position)]);
    const jsonText = JSON.stringify(found, null, 2);
    const jsonView = h("pre", { class: "json-view", tabindex: "0", "aria-label": "Item JSON" });
    const jsonPanel = h("div", { class: "json-panel", hidden: true }, jsonView);
    const status = h("span", { class: "quiet small json-status", "aria-live": "polite" });
    const structured = button("Structured", () => showView("structured"), { cls: "small", pressed: true });
    const asJson = button("JSON", () => showView("json"), { cls: "small", pressed: false });
    function showView(view) {
      const raw = view === "json";
      body.hidden = raw;
      jsonPanel.hidden = !raw;
      jsonView.textContent = raw ? jsonText : "";
      structured.setAttribute("aria-pressed", String(!raw));
      asJson.setAttribute("aria-pressed", String(raw));
    }
    const copyJson = async () => {
      status.textContent = "";
      if (!jsonView.textContent) jsonView.textContent = jsonText;
      const copied = await copyText(jsonText, jsonView);
      if (copied && jsonPanel.hidden) jsonView.textContent = "";
      status.textContent = copied ? "Copied."
        : "Not copied, because the browser does not allow it. The JSON is selected: press Ctrl+C or Cmd+C.";
    };
    return h("div", {},
      h("div", { class: "acts item-json-bar", role: "group", "aria-label": "Item view" },
        structured, asJson, button("Copy JSON", copyJson, { cls: "small" }), status),
      body, jsonPanel);
  },
};

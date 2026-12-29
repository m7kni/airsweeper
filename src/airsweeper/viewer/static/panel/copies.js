// Keep the source items openable even when they count as one transmission.
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { $, h } from "../core/dom.js";
import { redraw } from "../core/focus.js";
import { mhz, seconds } from "../core/format.js";
import { showPanel } from "../core/panel.js";
import { anchor, badge, button } from "../core/parts.js";
import { address } from "../core/router.js";
import { full } from "../core/time.js";
import { about, path } from "./shared/item.js";

const WHY = {
  known: "The conversation already links these calls as copies.",
  words: "The words match.",
  bytes: "The decoded bytes match.",
  sound: "The sender and the length of the sound match.",
};
const ref = ({ key, recording }) => ({ key, recording });

export default {
  title: "Receptions",
  async render(item, ctx) {
    const source = await about(item, ctx);
    if (!source || ctx.signal.aborted) return null;
    if (source.kind === "frame") return h("p", { class: "quiet" }, "Raw frame counts. Repeated control frames are not matched as copies.");
    if (source.kind === "signal") return null;
    const url = path(source, "receptions");
    const filters = { recording: source.recording };
    const found = await ctx.load(url, filters);
    if (!found.available || ctx.signal.aborted) return null;
    return comparison(source, url, filters, ctx.signal, found);
  },
};

// Only the timestamp and progress flag can change without changing the comparison.
const details = ({ refreshed, loading, ...rest }) => JSON.stringify(rest);

function comparison(source, url, filters, signal, initial) {
  const progress = h("p", { class: "quiet" }, "Still checking recordings. Counts may change.");
  const error = h("p", { class: "problem", role: "alert" });
  let saving = false;
  const box = h("div", { role: "group", "aria-label": "Compare receptions" }, contents(initial));
  if (!initial.loading) return box;

  // The panel's load cache keeps the first answer. Ask afresh, one request at a time.
  let shown = details(initial);
  let delay = 750;
  let timer;
  function schedule() {
    timer = setTimeout(refresh, delay + Math.random() * 250);
    delay = Math.min(7750, delay * 2);
  }
  async function refresh() {
    if (signal.aborted) return;
    let next;
    try {
      next = await get(url, filters, signal);
    } catch (problem) {
      if (signal.aborted) return;
      if (problem.retry) schedule();
      else progress.replaceWith(h("p", { class: "problem", role: "alert" }, problem.message));
      return;
    }
    if (signal.aborted) return;
    if (!next.available) {
      box.hidden = true;
      return;
    }
    const changed = details(next);
    const panel = $("#panel");
    const top = panel.scrollTop;
    if (changed !== shown) {
      redraw(() => box.replaceChildren(contents(next)));
      shown = changed;
    }
    if (next.loading) schedule();
    else progress.remove();
    panel.scrollTop = top;
  }
  signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
  schedule();
  return box;

  function contents(found) {
    const { items, reason, decided, transmissions, receptions, editable } = found;
    async function save(choice) {
      if (saving) return;
      saving = true;
      try {
        await send("POST", `${url}?recording=${source.recording}`, { items: items.map(ref), choice });
        // Reload the conversation too: its next Play must see the new choice.
        if (!signal.aborted) showPanel(address(), { again: true });
      } catch (problem) {
        error.textContent = problem.message;
      } finally {
        saving = false;
      }
    }
    const first = Math.min(...items.map((one) => Date.parse(one.t)));
    const recordings = [...new Set(items.map((one) => one.recording))];
    const row = (one) => {
      const name = found.recordings === 1 ? "Tuning" : `Recording ${recordings.indexOf(one.recording) + 1} ·`;
      const label = `${name} ${mhz(one.freq_hz)}`;
      const info = summary(one, name, label);
      if (source.kind !== "call") return info;
      const play = () => {
        const calls = [{ key: one.key, rec: one.recording, t: one.t, seconds: one.seconds }];
        document.dispatchEvent(new CustomEvent("viewer:play", { cancelable: true, detail: { calls } }));
      };
      // The display order may change when a late recording arrives. Keep focus on this copy.
      return h("div", { class: "reception-play", role: "group", "aria-label": label },
        button("Play", play, { cls: "small", icon: "play", name: `play:${one.recording}:${one.key}`, aria: `Play ${label}` }), info);
    };
    const summary = (one, name, label) => {
      const here = one.recording === source.recording && one.key === source.key;
      const delay = Date.parse(one.t) - first;
      const heard = [one.receiver && `Receiver ${one.receiver}`, full(one.t), delay > 0 && `${delay} ms later`,
        one.seconds !== null && seconds(one.seconds), one.snr_db !== null && `SNR ${one.snr_db} dB`,
        one.level_db !== null && `${one.level_db} dBFS`];
      const other = link(address().screen, { ...address(), item: { key: one.key, rec: one.recording } });
      // A new recording can renumber the labels while a link or Prefer has focus.
      const id = `${one.recording}:${one.key}`;
      const open = here ? h("strong", {}, `${label} (open)`) : anchor(label, other, { cls: "btn link" });
      if (!here) open.dataset.name = `reception:${id}`;
      return h("div", {},
        h("div", { class: "acts" }, open,
          one.preferred && badge("Preferred", { icon: "check", tone: "good" }),
          editable && (!one.preferred || !decided) && button("Prefer", () => save(ref(one)), { cls: "small", name: `prefer:${id}`, aria: `Prefer ${name.toLowerCase()} ${mhz(one.freq_hz)}` })),
        h("p", { class: "small quiet" }, heard.filter(Boolean).join(" · ")));
    };
    return h("div", {},
      h("strong", {}, `${receptions} reception${receptions === 1 ? "" : "s"}, ${transmissions} transmission${transmissions === 1 ? "" : "s"}`),
      items.length > found.recordings && h("p", {}, `${items.length} tunings in ${found.recordings} recording${found.recordings === 1 ? "" : "s"}`),
      found.loading && progress,
      items.length > 0 && [h("p", {}, decided ? badge(transmissions > 1 ? "Kept separate" : "Your choice") : badge(reason === "known" ? "Known copies" : "Likely copies"),
        " · ", WHY[reason], reason !== "known" && " Same type and frequency, within 0.1 seconds."),
        items.map(row),
        editable && h("div", { class: "acts" },
          transmissions === 1 && button("Keep separate", () => save("separate"), { cls: "small" }),
          decided && button("Reset choice", () => save("reset"), { cls: "small" })), error],
      found.covered_seconds !== null && h("p", { class: "small quiet" }, `${mhz(found.freq_hz)} recorded for ${seconds(found.covered_seconds)}. Overlaps count once.`));
  }
}

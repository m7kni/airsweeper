import { h } from "./dom.js";
import { button, field, note } from "./parts.js";
import { hearing, listenTo } from "./live-mix.js";

export const modes = ["nfm", "am", "usb", "lsb", "cw", "wfm"].map((m) => [m, m === "wfm" ? "WFM (meter only)" : m.toUpperCase()]);

function squelch(slot, value, disabled) {
  const output = h("span", {}, `${value} dBFS`);
  return h("label", {}, `Squelch ${slot + 1} `, output,
    h("input", { id: `live-squelch-${slot + 1}`, name: "squelch_dbfs", type: "range", min: -160, max: 0, value, disabled,
      on: { input: ({ target }) => { output.textContent = `${target.value} dBFS`; } } }));
}

export function receivers(r, draft, off, send) {
  const active = r.second;
  const second = draft.second ??= {};
  const controls = h("form", { class: "live-controls controls", on: {
    input: ({ target }) => { second[target.name] = target.value; },
    submit(event) {
      event.preventDefault();
      if (off) return;
      const fields = controls.elements;
      send({ slot: 1, hz: Math.round(fields.mhz.value * 1e6), mode: fields.mode.value, squelch_dbfs: Number(fields.squelch_dbfs.value) });
    },
  } }, field("VFO 2 MHz", { id: "live-vfo2-mhz", name: "mhz", type: "number", min: 0.000001, step: 0.000001, required: true, disabled: off,
    value: second.mhz ?? (active?.hz ?? r.hz) / 1e6 }),
    field("VFO 2 mode", { id: "live-vfo2-mode", name: "mode", options: modes, value: second.mode ?? active?.mode ?? "cw", disabled: off }),
    squelch(1, second.squelch_dbfs ?? active?.squelch_dbfs ?? -160, off),
    h("button", { id: "live-vfo2-tune", class: "btn", type: "submit", disabled: off }, "Tune VFO 2"),
    active && button(hearing(r.radio, 1) ? "Silence VFO 2" : "Listen to VFO 2", () => listenTo(r.radio, 1), { disabled: off || active.mode === "wfm" }),
    active && button("Remove VFO 2", () => send({ slot: 1, remove: true }), { disabled: off }));
  return [controls, (active?.mode === "wfm" || r.mode === "wfm") && note("WFM shows signal strength only. No programme audio.")];
}

export function primarySquelch(r, draft, off) {
  return squelch(0, draft.squelch_dbfs ?? r.squelch_dbfs ?? -160, off);
}

export function levels(r) {
  return (r?.levels ?? []).map((level, i) => `VFO ${i + 1}: ${level.dbfs} dBFS${level.squelched ? " · squelched" : ""}`).join("   /   ") + (r?.overload ? " · ADC near overload" : "");
}

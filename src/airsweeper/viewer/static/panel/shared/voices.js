// The configuration file can forbid comparison even when the viewer permits it.
import { get, send } from "../../core/api.js";
import { h } from "../../core/dom.js";
import { redraw } from "../../core/focus.js";
import { mhz } from "../../core/format.js";
import { button } from "../../core/parts.js";

export async function changeVoice(body) {
  await send("POST", "/calls/voices", body);
  document.dispatchEvent(new Event("viewer:voices"));
}

/** Controls in Calls apply everywhere. In the panel they apply to the selected call's tuning. */
export function voiceSettings(signal, call, initial) {
  const status = h("p", { role: "status", class: "small" });
  const choices = h("div", { class: "voice-options" });
  const box = h("details", { hidden: true }, h("summary", {}, call ? "Voice settings for this call" : "Private voice profiles"), choices, status);
  let revision = 0;
  const act = (body) => async ({ currentTarget }) => {
    if (currentTarget.hasAttribute("aria-busy")) return;
    currentTarget.setAttribute("aria-busy", "true");
    try {
      await changeVoice(body);
      status.textContent = body.purge ? "Voice profiles deleted. Recordings kept." : "Voice setting saved.";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      currentTarget.removeAttribute("aria-busy");
    }
  };
  const toggle = (label, scope, on, blocked) => button(`${label}: ${blocked ? "off in configuration" : on ? "on" : "off"}`,
    act({ ...scope, enabled: !on }), { cls: "small", name: label, pressed: on && !blocked, disabled: blocked });
  async function refresh() {
    const mine = ++revision;
    try {
      const p = initial || await get("/calls/voices", {}, signal);
      initial = null;
      if (signal.aborted || mine !== revision || !p.writable) return;
      box.hidden = false;
      const global = toggle("Compare voices", {}, p.enabled, !p.configured);
      const hz = call?.freq_hz;
      const mode = call?.type;
      const items = call ? [
        (!p.enabled || !p.configured) && h("small", {}, "Voice comparison is off globally."),
        toggle(mhz(hz), { freq_hz: hz }, !p.exclude_hz.includes(hz), p.blocked_hz.includes(hz)),
        toggle(mode, { protocol: mode }, !p.exclude_protocols.includes(mode), p.blocked_protocols.includes(mode)),
        button("Delete profiles on this channel", act({ purge: "channel", freq_hz: hz }), { cls: "small danger" }),
      ] : [global, button("Delete all voice profiles", act({ purge: "all" }), { cls: "small danger" })];
      redraw(() => choices.replaceChildren(...items.filter(Boolean), h("small", {}, "Turning off hides profiles and stops matching. Deletion cannot be undone. Recordings stay.")));
    } catch (error) {
      if (!signal.aborted) status.textContent = error.message;
    }
  }
  document.addEventListener("viewer:voices", refresh, { signal });
  refresh();
  return box;
}

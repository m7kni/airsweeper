// An energy burst has no search item or edit history. Its time and UID locate it in the harvest.
import { link } from "../core/address.js";
import { h } from "../core/dom.js";
import { hz, mhz } from "../core/format.js";
import { anchor, facts, note } from "../core/parts.js";
import { full } from "../core/time.js";

const PREFIX = "faint:";
export const isFaint = (item) => item.key.startsWith(PREFIX);
export const faintKey = ({ uid, t }) => `${PREFIX}${uid}:${t}`;

export default {
  async render({ key, rec }, ctx) {
    const [, uid, at] = key.match(/^faint:([0-9a-f]{32}):(.+)$/) || [];
    if (!uid || !rec) return note("This burst address is incomplete.");
    const row = await ctx.load(`/unknown/faint/${uid}`, { recording: rec, at });
    ctx.head({ icon: "q", dashed: true, type: "Energy burst", title: "Faint energy" });
    return h("div", {}, facts([
      ["Heard", full(row.t)], ["Receiver", row.receiver], ["Frequency", row.freq_hz && mhz(row.freq_hz)],
      ["Channel width", row.bandwidth_hz && hz(row.bandwidth_hz)], ["Duration", row.seconds != null && `${row.seconds} s`],
      ["Strength", row.snr_db != null && `${row.snr_db.toFixed(1)} dB`], ["Modulation", row.modulation],
      ["Occupied width", row.occupied_hz && hz(row.occupied_hz)], ["Spectral line spacing", row.line_hz && hz(row.line_hz)],
      ["Amplitude levels", row.levels],
    ].filter(([, value]) => value !== false)), row.noise && note("Likely noise. A weak real signal can look like this too."),
    anchor("See the signal", link("workbench", { filters: { recording: row.recording, ...row.range } }), { cls: "btn small", icon: "wave" }));
  },
};

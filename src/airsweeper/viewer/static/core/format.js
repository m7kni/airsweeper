export const count = (n) => Number(n).toLocaleString("en-GB");

/** A channel to the last hertz, because a copied value must find the same channel: "153.025 MHz". */
export const mhz = (hz) => `${(hz / 1e6).toFixed(6).replace(/0{1,3}$/, "")} MHz`;

/** A width or an offset: "12.5 kHz". */
export function hz(value) {
  const size = Math.abs(value);
  if (size >= 1e6) return `${(value / 1e6).toFixed(3)} MHz`;
  if (size >= 1e3) return `${(value / 1e3).toFixed(size < 1e4 ? 2 : 1)} kHz`;
  return `${Math.round(value)} Hz`;
}

const PAGERS = ["pocsag", "flex"];

/** What an identity was in an item. "Receiver" is our own radio everywhere, so nobody else has that name. */
export const roleName = (role, scheme) => (role !== "receiver" ? role.replaceAll(/[-_]/g, " ") : PAGERS.includes(scheme) ? "pager" : "recipient");

export function seconds(s) {
  if (s === null || s === undefined) return "length unknown";
  if (s < 0.9995) return `${Math.round(s * 1000)} ms`;
  if (s < 59.95) return `${s.toFixed(1)} s`;
  const whole = Math.round(s);
  return `${Math.floor(whole / 60)} min ${whole % 60} s`;
}

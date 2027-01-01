// Every time is stored in UTC and shown in one chosen zone.
import { keep, settings } from "./settings.js";

export const ZONES = [["Europe/London", "London"], ["UTC", "UTC"]];
const own = Intl.DateTimeFormat().resolvedOptions().timeZone;
if (own && !ZONES.some(([zone]) => zone === own)) {
  ZONES.push([own, own.split("/").pop().replaceAll("_", " ")]);
}

const HOUR = 3600e3;
const formats = new Map();

export const zone = () => (ZONES.some(([z]) => z === settings.zone) ? settings.zone : ZONES[0][0]);
export const zoneLabel = () => ZONES.find(([z]) => z === zone())[1];
export const setZone = (value) => keep({ zone: value });

function format(name, options) {
  const key = `${name} ${zone()}`;
  if (!formats.has(key)) formats.set(key, new Intl.DateTimeFormat("en-GB", { ...options, timeZone: zone() }));
  return formats.get(key);
}

const part = (format, t, type) => format.formatToParts(t).find((p) => p.type === type).value;
const ms = (t) => (typeof t === "number" ? t : new Date(t).getTime());

/** The clock reading in the zone, written as if it were UTC. */
function wall(t) {
  const options = { year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric", hourCycle: "h23" };
  const p = Object.fromEntries(format("wall", options).formatToParts(t).map((x) => [x.type, Number(x.value)]));
  return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second);
}

const offset = (t) => wall(t) - Math.floor(t / 1000) * 1000;

/**
 * The moments when the clock in the zone read this, such as "2030-10-27T01:30".
 * Two when the clocks went back over it, none when they went forward over it, otherwise one.
 */
export function moments(local) {
  const clock = Date.parse(`${local}Z`);
  if (Number.isNaN(clock)) throw new RangeError("not a date and time");
  const offsets = new Set([offset(clock - 24 * HOUR), offset(clock + 24 * HOUR)]);
  return [...offsets].map((o) => clock - o).filter((t) => wall(t) === clock).sort((a, b) => a - b);
}

/** One moment for a clock reading: the first of two, or the same distance after a skipped hour. */
export function moment(local) {
  const clock = Date.parse(`${local}Z`);
  return moments(local)[0] ?? clock - offset(clock - 24 * HOUR);
}

/** Start and end of a calendar day in the zone, such as "2030-10-27", which lasts 25 hours in London. */
export function day(date) {
  const next = new Date(Date.parse(`${date}T00:00Z`) + 24 * HOUR).toISOString().slice(0, 10);
  return [moment(`${date}T00:00`), moment(`${next}T00:00`)];
}

/** The date in the zone, such as "2030-10-27". */
export const dateOf = (t) => new Date(wall(ms(t))).toISOString().slice(0, 10);

/** Such as "BST". It says which side of a clock change a time is on. */
export const zoneName = (t) => part(format("name", { timeZoneName: "short" }), ms(t), "timeZoneName").replace(/^GMT\+0$/, "GMT");

const clock = (t) => new Date(wall(t)).toISOString().slice(11, 19);

/** "17:39:19". A reading that happened twice that night also gets its zone name. */
export function time(t) {
  t = ms(t);
  const near = offset(t - 3 * HOUR) !== offset(t + 3 * HOUR);
  const twice = near && moments(new Date(wall(t)).toISOString().slice(0, 19)).length > 1;
  return twice ? `${clock(t)} ${zoneName(t)}` : clock(t);
}

/** "Sat 7 Jun", with the year when it is not this year. */
export function date(t, now = Date.now()) {
  t = ms(t);
  const p = format("day", { weekday: "short", day: "numeric", month: "short" }).formatToParts(t);
  const [weekday, number, month] = ["weekday", "day", "month"].map((type) => p.find((x) => x.type === type).value);
  const year = dateOf(t).slice(0, 4);
  return `${weekday} ${number} ${month}${year === dateOf(now).slice(0, 4) ? "" : ` ${year}`}`;
}

/** "Sat 7 Jun, 17:39:19 BST", with optional fractional seconds for precise timelines. */
export function full(t, now, precise = false) {
  const instant = ms(t);
  const fraction = precise && instant % 1000 ? new Date(instant).toISOString().slice(19, 23) : "";
  return `${date(t, now)}, ${clock(instant)}${fraction} ${zoneName(t)}`;
}

export function ago(t, now = Date.now()) {
  const minutes = Math.max(0, Math.round((now - ms(t)) / 60e3));
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 1440) return `${Math.round(minutes / 60)} h ago`;
  const days = Math.round(minutes / 1440);
  return days === 1 ? "1 day ago" : `${days} days ago`;
}

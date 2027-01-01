// Each destination is [screen, label, icon, optional tab]. The shell also uses
// these screen names to admit direct links through the router.
import { link } from "./address.js";
import { get } from "./api.js";
import { $, h, styles } from "./dom.js";
import { editEvents } from "./editing.js";
import { count } from "./format.js";
import { icon } from "./icons.js";
import { startPalette } from "./palette.js";
import { keep, settings } from "./settings.js";
import { command } from "./shortcuts.js";
import { path as suggestions } from "./suggestions.js";
import { hideTip } from "./tips.js";

export const MENU = [
  ["Briefing", [
    ["home", "Home", "home"],
    ["day", "Day", "sun"],
    ["following", "Following", "bell"],
    ["alerts", "Alerts", "warn"],
  ]],
  ["Explore", [
    ["search", "Search", "search"],
    ["tags", "Saved views", "check", "saved"],
    ["calls", "Calls", "call"],
    ["messages", "Messages and data", "msg"],
    ["map", "Map", "map"],
    ["pictures", "Pictures", "pic"],
  ]],
  ["RF & Analysis", [
    ["live", "Live radio", "live"],
    ["workbench", "Workbench", "wave"],
    ["sweep", "Sweep history", "clock"],
    ["channels", "Channels", "wave"],
    ["trunked", "Trunked radio", "tree"],
    ["unknown", "Unknown signals", "q"],
    ["analysis", "Analysis", "chart"],
  ]],
  ["Library", [
    ["catalogue", "Catalogue", "packet"],
    ["collections", "Collections", "star"],
    ["identity", "Identities", "more"],
  ]],
  ["System", [
    ["recordings", "Recordings and jobs", "recording"],
    ["jobs", "Jobs Centre", "clock"],
    ["tags", "Tags and rules", "tag"],
    ["listening", "Listening tests", "play"],
    ["coverage", "Coverage", "meter"],
  ]],
];

/** Build once, keeping the badges and scroll position. Pass the parent screen
 * and the current tab to the returned function on each address change. */
export function startSidebar(unread) {
  styles("core/sidebar.css");
  startPalette(MENU);
  const desktop = matchMedia("(width > 900px)");
  const links = new Map();
  const toggle = h("button", { type: "button", class: "btn rail-toggle", on: { click: switchWidth } });
  const playing = h("span", { class: "rail-dot", hidden: true, role: "img", "aria-label": "Playing" });
  const openNames = h("span", { class: "rail-count", hidden: true, "aria-hidden": "true" });
  const nameCount = h("span", { id: "rail-name-count", hidden: true });
  const groups = MENU.map(([group, items]) => {
    const entries = items.map(([screen, label, picture, tab]) => {
      const href = link(screen, { tab });
      const entry = h("a", { href }, icon(picture), h("span", { class: "rail-label" }, label),
        screen === "alerts" && unread, screen === "live" && playing, screen === "tags" && !tab && openNames);
      links.set(href, entry);
      return entry;
    });
    return h("div", { class: "ng", role: "group", "aria-label": `${group} links` }, h("span", { class: "nh" }, group), entries);
  });
  const top = h("div", { class: "rail-top" }, toggle);
  $("#side").replaceChildren(top, h("div", { class: "rail-links" }, groups), nameCount);
  const tags = links.get(link("tags"));
  let overview;
  let reading = false;
  let due = false;

  function drawNames() {
    const n = overview?.open_count;
    const more = overview?.more === true;
    const compact = desktop.matches && settings.rail === true;
    const total = n ? count(n) : "";
    const label = n ? `${more ? `More than ${total}` : total} open name ${n === 1 ? "suggestion" : "suggestions"}` : "";
    openNames.hidden = !n;
    openNames.textContent = !n ? "" : compact && n > 99 ? "99+" : total + (more ? "+" : "");
    nameCount.textContent = label;
    if (n) tags.setAttribute("aria-describedby", nameCount.id);
    else tags.removeAttribute("aria-describedby");
    const title = $(".rail-label", tags).textContent;
    if (n) tags.dataset.tip = `${title} · ${label}`;
    else if (compact) tags.dataset.tip = title;
    else delete tags.dataset.tip;
  }

  async function refreshNames() {
    if (reading) { due = true; return; }
    if (document.hidden) return;
    reading = true;
    try {
      const reply = await get(`${suggestions}/overview`);
      if (!due) overview = Number.isSafeInteger(reply?.open_count) && reply.open_count > 0 ? reply : undefined;
    } catch {
      if (!due) overview = undefined;
    } finally {
      reading = false;
      // A decision (including one in another tab) can overtake the read.
      if (due) { due = false; refreshNames(); }
      else drawNames();
    }
  }

  function size() {
    const compact = desktop.matches && settings.rail === true;
    document.body.classList.toggle("rail", compact);
    top.hidden = !desktop.matches;
    toggle.setAttribute("aria-expanded", String(!compact));
    const action = compact ? "Expand sidebar" : "Collapse sidebar";
    toggle.dataset.tip = action;
    toggle.replaceChildren(icon(compact ? "next" : "prev"), h("span", { class: "rail-label" }, action));
    hideTip();
    for (const entry of links.values()) {
      if (compact) entry.dataset.tip = $(".rail-label", entry).textContent;
      else delete entry.dataset.tip;
    }
    drawNames();
  }
  function switchWidth() {
    if (!desktop.matches) return;
    keep({ rail: !settings.rail });
    size();
  }
  command("sidebar", switchWidth);
  desktop.addEventListener("change", size);
  size();
  editEvents.addEventListener("edited", refreshNames);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshNames(); });
  refreshNames();

  // Live sound is a stream in the view, not a recording in the player.
  const live = links.get(link("live"));
  for (const type of ["playing", "pause", "ended", "emptied", "error"]) {
    $("#view").addEventListener(type, ({ target }) => {
      if (target instanceof HTMLAudioElement && live.hasAttribute("aria-current")) playing.hidden = type !== "playing";
    }, true);
  }
  return (screen, tab) => {
    const current = links.get(link(screen, { tab })) || links.get(link(screen));
    $("#side [aria-current]")?.removeAttribute("aria-current");
    current?.setAttribute("aria-current", "page");
    if (current !== live) playing.hidden = true;
  };
}

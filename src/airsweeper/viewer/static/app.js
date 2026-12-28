// Starts the page: the menu, the header, and one file for each screen, detail section and action.
//
// A file that is not built yet says so itself, so building it needs no change here:
//   screens/   see core/router.js
//   panel/     see core/panel.js
//   actions/   see core/actions.js
//   core/player.js and core/recording-strip.js   start(element) fills the bar and unhides it
import { setActions } from "./core/actions.js";
import { link } from "./core/address.js";
import { get } from "./core/api.js";
import { $, $$, h } from "./core/dom.js";
import { editEvents, turn } from "./core/editing.js";
import { icon } from "./core/icons.js";
import { closePanel, setSections, showPanel } from "./core/panel.js";
import { button, head, tabs } from "./core/parts.js";
import { address, go, reset, startRouter } from "./core/router.js";
import { keep, settings, watchSettings } from "./core/settings.js";
import { command, drawShortcuts, help, startShortcuts } from "./core/shortcuts.js";
import { setZone, zone, ZONES } from "./core/time.js";
import { startTips } from "./core/tips.js";

const MENU = [
  ["Find", [["home", "Home", "home"], ["search", "Search", "search"], ["alerts", "Alerts", "bell"], ["catalogue", "Catalogue", "packet"], ["collections", "Collections", "star"]]],
  ["Listen and read", [["calls", "Calls", "call"], ["messages", "Messages and data", "msg"], ["trunked", "Trunked radio", "tree"], ["map", "Map", "map"], ["recordings", "Recordings", "recording"], ["pictures", "Pictures", "pic"]]],
  ["Examine", [["sweep", "Sweep history", "chart"], ["workbench", "Workbench", "wave"], ["unknown", "Unknown signals", "q"], ["analysis", "Analysis", "chart"]]],
  ["Now", [["live", "Live radio", "live"]]],
  ["Manage", [["tags", "Tags and rules", "tag"], ["listening", "Listening tests", "call"]]],
];
const QUICK = [["home", "Home", "home"], ["search", "Search", "search"], ["calls", "Calls", "call"], ["live", "Live", "live"]];
// Screens that are reached from another one, and the menu entry they belong to.
const UNDER = {
  __proto__: null, // the screen comes from the address, so it may be called "constructor"
  coverage: "search", identity: "search", following: "home", day: "home", devices: "messages", packets: "messages",
  measure: "workbench", compare: "workbench", unusual: "analysis", rules: "tags",
};
// Tabs that lead to more than one screen: [label, screen, tab].
const TABS = {
  __proto__: null,
  analysis: ["Comparison", [["Compare periods", "analysis"], ["Unusual evenings", "unusual"]]],
  messages: ["Kind of data", [["Messages", "messages"], ["Sensors", "devices", "sensors"], ["Meters", "devices", "meters"], ["Packets", "packets"]]],
  tags: ["What to manage", [["Tags", "tags"], ["Names", "tags", "names"], ["Corrections", "tags", "corrections"], ["Automatic rules", "rules"], ["History", "tags", "history"], ["Saved searches", "tags", "saved"], ["Needs a look", "tags", "review"]]],
};
const SECTIONS = ["conversation", "summary", "checks", "edits", "identities", "copies", "fields", "raw", "source", "redecode"];
const ACTIONS = ["tag", "queue", "map", "export", "rule", "follow", "alert", "compare", "bookmark", "listening"];
const BARS = { "recording-strip": "#strip", player: "#player", meaning: null };

const screens = [...MENU.flatMap(([, list]) => list.map(([name]) => name)), ...Object.keys(UNDER)];
const under = (screen) => UNDER[screen] || screen;
let incomplete = false;
const load = async (path) => {
  try {
    return (await import(path)).default;
  } catch (error) {
    console.error(error);
    incomplete = true;
    return null;
  }
};
const loadAll = (folder, names) => Promise.all(names.map(async (name) => [name, await load(`./${folder}/${name}.js`)]));

/** Only time bounds are common to all four data sets. A cursor belongs to just one. */
function top(at, title, sub, right) {
  const group = TABS[under(at.screen)];
  const parts = [head(title, sub, right)];
  if (!group) return parts;
  const [label, list] = group;
  const mine = list.filter(([, screen]) => screen === at.screen);
  const current = mine.find(([, , tab]) => tab === at.tab) || mine[0];
  const own = at.screen === "tags" || under(at.screen) === "analysis" ? {} : at.filters;
  const shared = under(at.screen) === "messages" ? { from: own.from, to: own.to } : own;
  parts.push(tabs(label, list.map((one) => {
    const filters = one === current ? own : shared;
    return [one[0], link(one[1], { filters, tab: one[2] }), one === current];
  })));
  return parts;
}

// One badge for the whole inbox. Do not interrupt listening for every reception.
const unread = h("span", { class: "badge", role: "status", hidden: true });
async function refreshBadge() {
  if (document.hidden) return;
  try {
    const response = await get("/alerts/count");
    unread.hidden = !response.unread;
    unread.textContent = response.unread ? String(response.unread) : "";
  } catch {
    unread.hidden = true;
  }
}
function drawMenu({ screen }) {
  const entry = under(screen);
  const item = ([name, label, picture], text = h("span", {}, label)) =>
    h("a", { href: link(name), "aria-current": name === entry && "page" }, icon(picture), text, name === "alerts" && unread);
  $("#side").replaceChildren(...MENU.map(([group, list]) =>
    h("div", { class: "ng" }, h("span", { class: "nh" }, group), list.map((one) => item(one)))));
  $("#bottom").replaceChildren(...QUICK.map((one) => item(one, one[1])),
    h("button", { type: "button", on: { click: () => menu(true) } }, icon("more"), "More"));
}

function menu(open) {
  document.body.classList.toggle("menu-open", open);
  $("#menub").setAttribute("aria-expanded", String(open));
  if (open) $("#side a").focus();
}
const menuOpen = () => document.body.classList.contains("menu-open");

const dark = () => (settings.theme ? settings.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches);
function drawTheme() {
  if (settings.theme) document.documentElement.dataset.theme = settings.theme;
  else delete document.documentElement.dataset.theme;
  $("#themeb").replaceChildren(icon("sun"), h("span", { class: "sr" }, dark() ? "Use the light theme" : "Use the dark theme"));
}

function startHeader() {
  $("#menub").append(icon("more"));
  $("#menub").addEventListener("click", () => menu(!menuOpen()));
  $("#shade").addEventListener("click", () => menu(false));
  $("#skip").addEventListener("click", (event) => {
    event.preventDefault();
    $("#main").focus();
  });
  $("#topf").addEventListener("submit", (event) => {
    event.preventDefault();
    const box = $("#topq");
    go(link("search", { filters: { q: box.value.trim() } }));
    box.value = "";
  });
  $("#zone").append(...ZONES.map(([value, label]) => h("option", { value, selected: value === zone() }, label)));
  $("#zone").addEventListener("change", (event) => {
    setZone(event.target.value);
    reset();
  });
  $("#helpb").addEventListener("click", help);
  drawTheme();
  $("#themeb").addEventListener("click", () => {
    const theme = dark() ? "light" : "dark";
    keep({ theme });
    drawTheme();
  });
}

command("search", () => {
  const box = $("#view input[type=search]") || $("#topq");
  box.focus();
  box.select();
});
command("undo", () => turn(undefined, "undo"));
command("close", () => {
  if (!menuOpen()) return closePanel();
  menu(false);
  return $("#menub").focus();
});

startHeader();
refreshBadge();
setInterval(refreshBadge, 60_000);
document.addEventListener("visibilitychange", refreshBadge);
document.addEventListener("alerts-changed", refreshBadge);
// The header is usable while the other modules are still loading.
watchSettings((saved) => {
  // A running player and its queue stay under this tab's control.
  Object.assign(settings, { theme: saved.theme, zone: saved.zone, singleKeyShortcuts: saved.singleKeyShortcuts });
  drawTheme();
  drawShortcuts();
  if ($("#zone").value !== zone()) {
    $("#zone").value = zone();
    reset();
  }
});
// Optional reporting never holds up the first route or a later navigation.
let reportView;
let current;
fetch("/client.json").then((reply) => reply.json()).then(async (options) => {
  if (!options) return;
  const { startFaro } = await import("./core/faro.js");
  reportView = startFaro(options, {
    screens, version: options.version,
    load: async (policy) => (await import("./core/faro-loader.js")).load(policy, screens),
  });
  if (current) reportView(current);
}).catch(() => { /* The viewer also works without reporting. */ });

startTips();
startShortcuts((screen) => go(link(screen)));
const [sections, actions, bars] = await Promise.all([loadAll("panel", SECTIONS), loadAll("actions", ACTIONS), loadAll("core", Object.keys(BARS))]);
if (incomplete) $("#top").append(h("div", { role: "alert", class: "acts problem" },
  "Some parts of the page did not load.", button("Reload", () => location.reload(), { cls: "small" })));
setSections(sections);
setActions(actions);
for (const [name, bar] of bars) if (BARS[name]) bar?.start?.($(BARS[name]));
editEvents.addEventListener("edited", () => showPanel(address(), { again: true }));
startRouter({
  screens,
  head: top,
  changed(at, how) {
    current = at;
    reportView?.(at);
    if (menuOpen()) menu(false);
    drawMenu(at);
    showPanel(at, how);
  },
});

// Only an explicit mark advances the shared position. The queue stays in this browser.
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { columns } from "../core/chart.js";
import { confirm } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { count } from "../core/format.js";
import { anchor, badge, button, facts, field, note } from "../core/parts.js";
import { playAllButton, playedMarker, readingList } from "../core/player-scan.js";
import { add } from "../core/player.js";
import { region } from "../core/states.js";
import { full, zone, zoneLabel } from "../core/time.js";
import { toast } from "../core/toast.js";

const tile = (label, n) => h("div", { class: "tile" }, label, h("b", {}, count(n)));
const page = (id) => link("following", { filters: { id } });

function activity(ctx, id, data, reload) {
  const path = `/follows/${id}`;
  const stop = () => confirm({ title: "Stop following?", action: "Stop following",
    text: `Forget the read position for ${data.name}. Any alert and its history stay in Alerts. This does not delete any saved search.`,
    onConfirm: async () => {
      await send("DELETE", path);
      ctx.go(link("following"), { replace: Boolean(ctx.filters.id) });
    },
  });
  const mark = async ({ currentTarget }) => {
    currentTarget.disabled = true;
    try {
      await send("POST", `${path}/seen`, { marker: data.marker });
      await reload();
    } catch (error) {
      toast(error.message);
    } finally {
      currentTarget.disabled = false;
    }
  };
  const rows = data.week.map(({ date, count: n }) => ({ label: date, short: date.slice(5), values: [n] }));
  const queue = data.audible_calls > data.queue.length ? `Queue newest ${data.queue.length} calls with sound` : "Queue unheard calls";
  const all = playAllButton(async (offset = 0, signal) => {
    const page = offset ? await get(path, { queue_offset: offset, marker: data.marker, days: zone() }, signal) : data;
    const next = offset + page.queue.length;
    return { calls: page.queue, after: next < page.audible_calls && page.queue.length ? next : null };
  }, ctx.signal, !data.queue.length);
  const sound = data.unseen_calls && !data.audible_calls
    ? "None of the unseen calls has sound to queue."
    : "The queue includes late calls with sound.";
  return h("div", {},
    data.loading && note("Recordings are still being indexed. Refresh to check for more matches."),
    h("div", { class: "tiles" }, tile("Unread items", data.new + data.late),
      tile("New calls", data.calls), tile("Other new items", data.new - data.calls),
      tile("New participants", data.total_participants), tile("Imported late", data.late)),
    h("div", { class: "two" },
      h("div", {}, h("section", { class: "card" }, h("h2", {}, "Since the last mark"),
        facts([["Last heard", data.last ? full(data.last) : "Nothing yet"], ["Marked seen", data.marked ? full(data.marked) : "Not yet"]]),
        h("div", { class: "acts" }, button("Mark all as seen", mark, { cls: "main" }),
          all, button(queue, () => add(data.queue), { disabled: !data.queue.length })),
        h("p", { class: "quiet small", style: { marginTop: "10px" } }, sound, " Marking covers all matches on every browser.")),
      h("section", { class: "card" }, h("h2", {}, "New participants"),
        data.participants.length ? h("div", { class: "acts" }, data.participants.map((who) =>
          anchor(who.name || who.value, link("identity", { filters: { id: who.id } }), { cls: "btn small" })),
        data.total_participants > data.participants.length && "Only the first twelve are shown.") : h("p", { class: "quiet" }, "No new participants.")),
      h("div", { class: "acts" },
        anchor("Set up alerts", link("alerts", { tab: "follow", filters: { id } }), { cls: "btn small", icon: "bell" }),
        button("Stop following", stop, { cls: "small" }))),
      h("div", {}, h("section", { class: "card" }, h("h2", {}, `Last seven days (${zoneLabel()})`), columns({ label: "Matches by day", rows })),
      h("section", { class: "card" }, h("h2", {}, "Unseen items"),
        data.items.length ? h("ul", { class: "plain" }, data.items.map((item) => h("li", {},
          anchor(full(item.t), link("following", { filters: { id }, item }), { cls: "" }),
          h("span", {}, item.kind), item.kind === "call" && playedMarker([item], ctx.signal), badge(item.late ? "Imported late" : "New", { tone: item.late ? "" : "good" }))))
          : h("p", { class: "quiet" }, "Nothing unseen."),
        data.new + data.late > data.items.length && h("p", { class: "quiet small" }, "Only the latest twenty are shown.")))));
}

function overview(follows, current) {
  return h("section", { class: "card" }, h("table", {}, h("caption", {}, "Follow overview"),
    h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Follow"), h("th", { scope: "col" }, "Unread items"))),
    h("tbody", {}, follows.map(({ id, name, unread }) => h("tr", { "data-key": id },
      h("th", { scope: "row" }, h("a", { href: page(id), "aria-current": id === current ? "page" : undefined }, name)),
      h("td", {}, unread == null ? "Open to count" : badge(`${count(unread)} unread`)))))),
    follows.some(({ unread }) => unread == null) && note("Some counts took too long. Open a follow to read it."));
}

export default {
  title: "Following",
  render(view, ctx) {
    const plain = { ...ctx, address: { ...ctx.address, filters: {} } };
    const list = region(plain, {
      load: (signal) => get("/follows", { counts: 1 }, signal),
      show({ follows }) {
        if (!follows.length) return h("section", { class: "card" }, h("h2", {}, "Nothing followed yet"),
          h("p", {}, "Choose a talkgroup, identity or frequency in Search and select Follow. You can also follow a saved search."),
          h("div", { class: "acts" }, anchor("Search", link("search")), anchor("Saved searches", link("tags", { tab: "saved" }))));
        const id = ctx.filters.id?.[0] || follows[0].id;
        if (!follows.some((one) => one.id === id)) return anchor("See what you still follow", link("following"));
        const detail = region(plain, {
          load: (signal) => get(`/follows/${id}`, { days: zone() }, signal),
          show: (data) => activity(ctx, id, data, list.reload),
        });
        detail.reload();
        return h("div", {}, overview(follows, id), h("div", { class: "card acts" },
          field("Following", { options: follows.map((one) => [one.id, one.name]), value: id, style: { maxWidth: "36ch" },
            on: { change: ({ target }) => ctx.go(page(target.value)) } }), button("Refresh", list.reload)), detail.node);
      },
    });
    view.refreshFollows = list.reload;
    view.append(...ctx.head("New matches since you last marked them as seen.", anchor("Home", link("home"))), list.node);
    list.reload();
  },
  resume: (view) => { if (!readingList()) view.refreshFollows?.(); },
};

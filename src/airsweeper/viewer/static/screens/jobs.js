// The same bounded job list serves Jobs Centre and Recordings Operations.
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { confirm } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { watchChanges } from "../core/events.js";
import { count } from "../core/format.js";
import { anchor, badge, button } from "../core/parts.js";
import { region } from "../core/states.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const small = { cls: "small" };
const kinds = { __proto__: null, export: "Export", edit: "Edit", turn: "Undo or redo", clip_decode: "Clip reading" };
const states = { __proto__: null, waiting: "Waiting", running: "Running", done: "Complete", failed: "Failed", cancelled: "Cancelled" };
const verbs = { __proto__: null, pause: "Pause", resume: "Resume", retry: "Retry" };
const when = (stamp) => stamp ? h("time", { datetime: stamp }, full(stamp)) : "—";

function row(job, control, writable, reload, signal) {
  const { id, state, kind, progress, total, made, started, finished, file } = job;
  const name = kinds[kind] || "Job";
  const status = control?.action === "resume" ? "Paused" : states[state] || "Unknown";
  const active = state === "waiting" || state === "running";
  const update = (path, data) => send("POST", path, data).then(() => { if (!signal.aborted) reload(); });
  const change = (path, data) => async ({ currentTarget: trigger }) => {
    if (trigger.hasAttribute("aria-disabled")) return;
    trigger.setAttribute("aria-disabled", "true");
    try { await update(path, data); }
    catch (error) {
      toast(error.message);
      if (error.status === 409 && !signal.aborted) reload();
    } finally { trigger.removeAttribute("aria-disabled"); }
  };
  const download = async ({ currentTarget: trigger }) => {
    if (trigger.hasAttribute("aria-disabled")) return;
    trigger.setAttribute("aria-disabled", "true");
    try {
      const { file: ready } = await get(`/exports/${id}/check`, {}, signal);
      if (!signal.aborted && ready === file) h("a", { href: file, download: true }).click();
    } catch (error) {
      if (!signal.aborted) toast(error.message);
    } finally { trigger.removeAttribute("aria-disabled"); }
  };
  return h("tr", { "data-key": id }, h("th", { scope: "row" }, name, h("div", { class: "small quiet" }, id.slice(0, 8))),
    h("td", {}, badge(status, { tone: state === "failed" ? "bad" : state === "done" ? "good" : "" })),
    h("td", {}, total > 0 && h("progress", { max: total, value: progress, "aria-label": `${name} progress` }),
      h("div", { class: "small num" }, total > 0 ? `${count(progress)} of ${count(total)}` : `${count(progress)} steps`)),
    h("td", {}, when(made)), h("td", {}, when(started)), h("td", {}, when(finished)),
    h("td", {}, h("div", { class: "acts" },
      control && button(verbs[control.action], change(`/operations/jobs/${id}`, { action: control.action, version: control.version }),
        { ...small, aria: `${verbs[control.action]} ${name.toLowerCase()} ${id.slice(0, 8)}` }),
      writable && active && button("Cancel", () => confirm({ title: `Cancel this ${name.toLowerCase()}?`, action: "Cancel job",
        text: "Completed steps stay. The job stops before its next step.", onConfirm: () => update(`/jobs/${id}/cancel`) }),
      { ...small, aria: `Cancel ${name.toLowerCase()} ${id.slice(0, 8)}` }),
      file && button("Download export", download, { ...small, icon: "down" }))));
}

/** Append the job list to an existing page and return its refresh callback. */
export function jobs(view, ctx, { standalone = false } = {}) {
  const part = region({ ...ctx, address: { filters: {} } }, {
    load: (signal) => get("/jobs", { controls: 1 }, signal),
    show({ jobs: rows, actions = [], writable }) {
      if (!rows.length) return h("p", { class: "quiet" }, "No background jobs yet.");
      const controls = new Map(actions.map((action) => [action.id, action]));
      return h("div", { class: "card" }, h("div", { class: "scroll", tabindex: "0", role: "region", "aria-label": "Recent background jobs" },
        h("table", { "aria-label": "Background jobs" },
          h("thead", {}, h("tr", {}, ["Job", "State", "Progress", "Created", "Started", "Finished", "Actions"].map((name) => h("th", { scope: "col" }, name)))),
          h("tbody", {}, rows.map((job) => row(job, controls.get(job.id), writable, part.reload, ctx.signal))))),
        rows.length === 100 && h("p", { class: "quiet" }, "Showing the newest 100 jobs."));
    },
  });
  const controls = h("div", { class: "acts" }, button("Refresh jobs", part.reload),
    standalone ? anchor("Recordings Operations", link("recordings", { tab: "operations" })) : anchor("Open Jobs Centre", link("jobs")));
  view.append(...(standalone ? ctx.head("Progress and results from background work on this viewer.", controls)
    : [h("div", { class: "head" }, h("h2", {}, "Background jobs"), controls)]), part.node);
  let scheduled;
  const stop = watchChanges("job", () => {
    if (scheduled !== undefined || !view.isConnected || document.hidden) return;
    scheduled = setTimeout(() => {
      scheduled = undefined;
      if (view.isConnected && !document.hidden) part.reload();
    }, 1500);
  }, 15_000);
  ctx.signal.addEventListener("abort", () => { stop(); clearTimeout(scheduled); }, { once: true });
  part.reload();
  return part.reload;
}

export default {
  title: "Jobs Centre",
  render(view, ctx) { view.refreshJobs = jobs(view, ctx, { standalone: true }); },
  resume(view) { view.refreshJobs?.(); },
};

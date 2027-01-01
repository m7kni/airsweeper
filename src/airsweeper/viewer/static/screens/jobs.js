// The same bounded job list serves Jobs Centre and Recordings Operations.
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { h } from "../core/dom.js";
import { watchChanges } from "../core/events.js";
import { count } from "../core/format.js";
import { anchor, badge } from "../core/parts.js";
import { full } from "../core/time.js";
import { operationRegion } from "./recordings/operation-region.js";

const small = { cls: "small" };
const kinds = { __proto__: null, export: "Export", edit: "Edit", turn: "Undo or redo", clip_decode: "Clip reading" };
const states = { __proto__: null, waiting: "Waiting", running: "Running", done: "Complete", failed: "Failed", cancelled: "Cancelled" };
const verbs = { __proto__: null, pause: "Pause", resume: "Resume", retry: "Retry" };
const when = (stamp) => stamp ? h("time", { datetime: stamp }, full(stamp)) : "—";

export const loadJobs = (signal) => get("/jobs", { controls: 1 }, signal);

function actionButton(offer, control) {
  const { id, kind, action, version } = offer;
  const verb = verbs[action];
  return verb && control(id, `${verb} ${(kinds[kind] || "Job").toLowerCase()} ${id.slice(0, 8)}`,
    () => send("POST", `/operations/jobs/${id}`, { action, version }), { ...small, name: `job-${id}` });
}

function row(job, offer, control, signal) {
  const { id, state, kind, progress, total, made, started, finished, file, cancellable } = job;
  const name = kinds[kind] || "Job";
  const status = offer?.action === "resume" ? "Paused" : states[state] || "Unknown";
  const download = async () => {
    const { file: ready } = await get(`/exports/${id}/check`, {}, signal);
    if (signal.aborted) return;
    if (ready !== file) throw new Error("This export is no longer available.");
    h("a", { href: file, download: true }).click();
  };
  return h("tr", {}, h("th", { scope: "row" }, name, h("div", { class: "small quiet" }, id.slice(0, 8))),
    h("td", {}, badge(status, { tone: state === "failed" ? "bad" : state === "done" ? "good" : "" })),
    h("td", {}, total > 0 && h("progress", { max: total, value: progress, "aria-label": `${name} progress` }),
      h("div", { class: "small num" }, total > 0 ? `${count(progress)} of ${count(total)}` : `${count(progress)} steps`)),
    h("td", {}, when(made)), h("td", {}, when(started)), h("td", {}, when(finished)),
    h("td", {}, h("div", { class: "acts" },
      offer && actionButton(offer, control),
      cancellable && control(id, "Cancel", () => send("POST", `/jobs/${id}/cancel`), {
        ...small, name: `cancel-${id}`, aria: `Cancel ${name.toLowerCase()} ${id.slice(0, 8)}`,
        ask: { title: `Cancel this ${name.toLowerCase()}?`, action: "Cancel job",
          text: "Completed steps stay. The job stops before its next step." },
      }),
      file && control(id, "Download export", download, { ...small, name: `download-${id}`, icon: "down" }))));
}

/** Show all offered actions. Operations can fall back to its queue response if the job list is unavailable. */
export function showJobs({ jobs: rows = [], actions, available, error }, control, signal, queue = []) {
  const offered = actions ?? queue;
  const controls = new Map(offered.map((action) => [action.id, action]));
  const listed = new Set(rows.map((job) => job.id));
  const older = offered.filter(({ id }) => !listed.has(id));
  return h("div", { "data-key": "viewer-jobs" },
    error ? h("p", { role: "status" }, "Recent jobs could not be loaded. ", error)
      : available === false ? h("p", { role: "status" }, "Background jobs are not installed in this search copy.")
      : rows.length ? h("div", { class: "scroll", tabindex: "0", role: "region", "aria-label": "Recent background jobs" },
        h("table", { "aria-label": "Background jobs" },
          h("thead", {}, h("tr", {}, ["Job", "State", "Progress", "Created", "Started", "Finished", "Actions"].map((name) => h("th", { scope: "col" }, name)))),
          h("tbody", {}, rows.map((job) => row(job, controls.get(job.id), control, signal)))))
        : h("p", { class: "quiet" }, "No background jobs yet."),
    controls.size > 0 && h("p", { class: "quiet" }, "Pause between steps. Only failed clip readings can be retried here."),
    rows.length === 100 && h("p", { class: "quiet" }, "Showing the newest 100 jobs."),
    older.length > 0 && h("div", {}, h("p", {}, "Other available job actions"),
      h("div", { class: "acts" }, older.map((offer) => actionButton(offer, control)))));
}

export default {
  title: "Jobs Centre",
  render(view, ctx) {
    const part = operationRegion({ ...ctx, address: { filters: {} } }, "Refresh jobs", loadJobs,
      (report, control) => h("section", { class: "card" }, showJobs(report, control, ctx.signal)));
    view.append(...ctx.head("Progress and results from background work on this viewer.",
      h("div", { class: "acts" }, part.refresh, anchor("Recordings Operations", link("recordings", { tab: "operations" })))), part.node);
    let scheduled;
    const stop = watchChanges("job", () => {
      if (scheduled !== undefined || !view.isConnected || document.hidden) return;
      scheduled = setTimeout(() => {
        scheduled = undefined;
        if (view.isConnected && !document.hidden) part.reload();
      }, 1500);
    }, 15_000);
    ctx.signal.addEventListener("abort", () => { stop(); clearTimeout(scheduled); }, { once: true });
    view.refreshJobs = part.reload;
    part.reload();
  },
  resume(view) { view.refreshJobs?.(); },
};

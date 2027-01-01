// The model worklist is not a transcript word search or a saved Search scope.
import { link } from "../../core/address.js";
import { ApiError, get } from "../../core/api.js";
import { h } from "../../core/dom.js";
import { redraw } from "../../core/focus.js";
import { count } from "../../core/format.js";
import { anchor, button, field, fieldErrors } from "../../core/parts.js";
import { callWorkRows, question } from "../../core/results.js";
import { full } from "../../core/time.js";
import { QUALITY_NOTE, transcriptScore } from "../../panel/shared/transcript-quality.js";

export const SPEECH_PATH = "/calls/conversations";
const STATES = Object.freeze({ __proto__: null, done: "Done", waiting: "Waiting", no_speech: "No speech", failed: "Failed", not_allowed: "Not allowed" });
const TOO_LARGE = "No complete speech worklist is ready for this copy.";
const UNAVAILABLE = "Speech worklists are unavailable on this copy. The viewer or its speech queue may need an update.";
const present = (value) => [value].flat().some((part) => String(part ?? "").trim());
const invalid = (message, code = "bad_filter", status = 400) => new ApiError({ code, message, retry: false }, status);
const validModel = (value) => typeof value === "string" && value.length > 0 && value.length <= 100 && !/[^A-Za-z0-9_-]/.test(value);
const validVersion = (value) => typeof value === "string" && !!value.trim() && Array.from(value).length <= 200 && !value.includes("\0");
const validScore = (value) => Number.isFinite(value) && Math.abs(value) <= 1e39;
export const hasSpeech = (filters) => present(filters.speech);

function selector(given) {
  try {
    const [value, ...rest] = [given].flat();
    const asked = JSON.parse(value);
    if (!rest.length && validModel(asked?.model) && Object.keys(asked).every((key) => ["model", "state", "version", "score_below", "generation"].includes(key)) &&
        (!("generation" in asked) || (typeof asked.generation === "string" && /^[a-f0-9]{32}$/.test(asked.generation) &&
          "state" in asked && !("score_below" in asked) && !("version" in asked))) &&
        (!("state" in asked) || (typeof asked.state === "string" && Object.hasOwn(STATES, asked.state))) &&
        ("score_below" in asked ? validScore(asked.score_below) && validVersion(asked.version) && (!asked.state || asked.state === "done")
          : !("version" in asked))) return asked;
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
  }
  throw invalid("Choose one speech model and state. A score threshold needs one model version and a finite score for done speech.");
}

export function speechConflict(filters, sort, during) {
  if (present(during) || ["q", "text", "said", "note", "name", "place", "correction", "filter"].some((key) => present(filters[key]) || present(filters[`exclude_${key}`])) ||
      [filters.has, filters.exclude_has].some((has) => [has].flat().includes("transcript")) ||
      [filters.mode].flat().some((mode) => mode && mode !== "exact") || present(filters.hybrid)) {
    return "Speech worklists cannot be combined with a word search, a transcript filter or a saved structured search. Use the call filters instead.";
  }
  if (sort && sort !== "newest") return "Speech worklists use newest first. Choose Newest before applying a speech filter.";
  if ([filters.kind].flat().some((kind) => kind && kind !== "call")) return "Speech worklists contain calls only.";
  return "";
}

/** The same scoped question for the page, counts, arrivals, playback and the freeze body. */
export function speechScope(filters, { rows, sort, during }) {
  if (!hasSpeech(filters)) return undefined;
  const view = rows ? "rows" : "cards";
  const reading = () => selector(filters.speech);
  function scoped(effective) {
    const conflict = speechConflict(filters, sort, during);
    if (conflict) throw invalid(conflict);
    // The service already restricts to calls. An explicit non-call kind was refused above.
    const { speech, kind, ...structural } = effective;
    const query = question(structural);
    const selected = reading();
    if (!rows || query.filter !== "{}" || query.q) delete selected.generation;
    return { ...query, speech: selected, view };
  }
  return {
    view, of: rows ? callWorkRows(SPEECH_PATH) : undefined, label: speechFilterLabel, play: playSpeech,
    ask(effective) {
      const request = scoped(effective);
      return { ...request, speech: JSON.stringify(request.speech) };
    },
    expiryAction(effective) {
      // Reloading the same address cannot replace an expired archive generation.
      if (scoped(effective).speech.generation) return anchor("Open current speech totals", link("coverage"), { cls: "btn main" });
    },
    check(reply, marker) {
      // An older viewer can silently ignore unknown query parameters and return an ordinary page.
      const { model } = reading();
      if (reply.view !== view || !reply.marker || reply.items.some((row) => row.speech?.model !== model)) {
        throw invalid(UNAVAILABLE, "speech_unavailable", 503);
      }
      if (marker && marker !== reply.marker) throw invalid("The speech worklist changed. Load it again.", "list_expired", 410);
      return reply;
    },
    freeze(effective, marker) {
      return { ...scoped(effective), marker };
    },
  };
}

export const speechLabel = (reading) => transcriptScore(reading) || (reading && `${STATES[reading.state]} (${reading.model})`);

export function speechFilterLabel(value) {
  try {
    const asked = selector(value);
    const state = "score_below" in asked ? `${asked.version} score below ${asked.score_below}` : STATES[asked.state];
    return `Speech: ${asked.model}${state ? ` · ${state}` : ""}`;
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    return "Unreadable speech filter";
  }
}

export const speechAudio = (row) => (row.members ?? [row]).filter(({ sound }) => sound)
  .map(({ key, recording }) => ({ key, rec: recording }));

export function playSpeech(row) {
  const calls = speechAudio(row);
  return calls.length > 0 && button(calls.length === 1 && !row.members ? "Play call" : "Play matching calls", () => {
    document.dispatchEvent(new CustomEvent("viewer:play", { cancelable: true, detail: { calls } }));
  }, { cls: "small play-all", icon: "play" });
}

export const loadSpeech = (signal) => get("/coverage/speech", {}, signal);
const unavailable = (report) => report?.state === "too_large" ? TOO_LARGE : UNAVAILABLE;

export function speechProgress(report) {
  const title = "Speech transcription";
  return h("section", { class: "card", "aria-label": title }, h("h2", {}, title),
    report?.state === "current" && report.as_of && h("p", { class: "quiet small" }, `Counted at ${full(report.as_of)}`),
    report?.state !== "current" ? h("p", { class: "quiet" }, unavailable(report)) : report.models.map((model) => {
      const total = Object.keys(STATES).reduce((n, state) => n + model[state], 0);
      const complete = model.done + model.no_speech;
      return h("section", {}, h("h3", {}, model.model),
        total > 0 && h("progress", { max: total, value: complete, "aria-label": `${model.model}: done or no speech` }),
        h("p", { class: "quiet small" }, `${count(complete)} of ${count(total)} done or no speech`),
        h("ul", {}, Object.entries(STATES).map(([state, label]) => {
          const text = `${count(model[state])} ${label.toLowerCase()}`;
          const href = link("calls", { tab: "calls", filters: { speech: JSON.stringify({ model: model.model, state,
            ...(report.generation && { generation: report.generation }) }) } });
          return h("li", {}, model[state] > 0 ? anchor(text, href, { cls: "", aria: `${model.model}: ${text}` }) : text);
        })));
    }));
}

export function speechControls(filters, open, signal, conflict) {
  let selected;
  if (hasSpeech(filters)) {
    try { selected = selector(filters.speech); }
    catch (error) { if (!(error instanceof ApiError)) throw error; }
  }
  const summary = h("summary", { id: "speech-filter-summary" }, "Transcript status / confidence");
  const body = h("div");
  let loaded = false;
  const node = h("details", { open: hasSpeech(filters), on: { toggle: () => { if (node.open) load(); } } }, summary, body);
  const clear = hasSpeech(filters) && button("Clear speech filter", () => open((now) => ({ ...now, speech: "" })), { cls: "small" });
  if (clear) node.append(clear);

  async function load() {
    if (loaded || signal.aborted) return;
    loaded = true;
    body.replaceChildren(h("p", { class: "quiet", role: "status" }, "Checking speech models…"));
    try {
      const report = await loadSpeech(signal);
      if (signal.aborted) return;
      if (report?.state !== "current") body.replaceChildren(h("p", { class: "quiet" }, unavailable(report)));
      else draw(report.models);
    } catch (error) {
      if (signal.aborted) return;
      body.replaceChildren(h("p", { class: "quiet" }, "Speech models did not load. ", button("Try speech models again", () => {
        loaded = false;
        summary.focus();
        load();
      }, { cls: "link" })));
    }
  }

  function draw(models) {
    const problem = h("p", { class: "problem", role: "alert" });
    const errors = fieldErrors(problem);
    const options = models.map(({ model }) => [model, model]);
    if (selected && !options.some(([model]) => model === selected.model)) options.unshift([selected.model, `${selected.model} (unavailable)`]);
    const model = field("Speech model", { name: "model", id: "speech-model", value: selected?.model, required: true,
      options: [["", "Choose one model"], ...options] });
    const state = field("Transcript state", { name: "state", id: "speech-state", value: selected?.state,
      options: [["", "Any state"], ...Object.entries(STATES)] });
    const version = field("Model version", { id: "speech-version", name: "version", value: selected?.version });
    const score = field("Score below", { id: "speech-below", name: "below", value: selected?.score_below, type: "number", step: "any" });
    function submit(event) {
      event.preventDefault();
      errors.clear();
      const data = new FormData(event.currentTarget);
      const [model, state, version, below] = ["model", "state", "version", "below"].map((key) => data.get(key));
      const input = (name) => event.currentTarget.elements.namedItem(name);
      if ((version || below) && (!validVersion(version) || !below || !validScore(Number(below)) || (state && state !== "done"))) {
        errors.show("Set a model version and a finite score for done speech. The score must be strictly below the number given.", input("version"), input("below"), input("state"));
        return;
      }
      open((now) => ({ ...now, call_visibility: now.call_visibility || (hasSpeech(now) ? "" : "visible"),
        speech: JSON.stringify({ model, ...(state && { state }), ...(below && { version, score_below: Number(below) }) }) }));
    }
    redraw(() => body.replaceChildren(h("form", { on: { submit, input: errors.edited } },
      conflict && h("p", { class: "quiet small" }, conflict),
      h("fieldset", { disabled: Boolean(conflict) }, h("legend", { class: "sr" }, "Speech worklist"),
        model, state, version, score,
        h("p", { class: "quiet small" }, "For a score threshold, enter the exact model version shown beside its transcript score. Only lower scores from that version match."),
        h("p", { class: "quiet small" }, QUALITY_NOTE),
        h("button", { class: "btn small", type: "submit" }, "Apply speech filter")), problem)));
  }
  if (node.open) load();
  return node;
}

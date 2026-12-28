// The test URL is stable. Progress and the secret order belong to the edit store.
import { choose } from "../actions/listening.js";
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { $, h } from "../core/dom.js";
import { anchor, button, check, field, note } from "../core/parts.js";
import { singleKeysEnabled } from "../core/shortcuts.js";
import { full } from "../core/time.js";

const kinds = { transcript: "Compare transcripts", sound: "Compare sound", words: "Type the words", ratings: "Rate comfort and clarity" };
const labels = { no_speech: "No speech", none: "None right", best: "Best", same: "No difference", skip: "Skipped",
  words: "References", ratings: "Rated", clarity_same: "No difference in clarity", comfort_same: "No difference in comfort" };
const url = (id, tab) => link("listening", { filters: { id }, tab });
const base = (id) => `/listening/${encodeURIComponent(id)}`;
const home = () => anchor("All tests", link("listening"));
const names = ["A", "B", "C"];
const title = (test) => test.name || kinds[test.kind];
const progress = ({ done, total }) => h("div", { class: "acts num" },
  h("progress", { value: done, max: total, "aria-label": "Test progress" }), `${done} of ${total} answered`);

function list({ tests, editable }) {
  const start = () => choose({ address: { filters: {} } });
  return [
    h("section", { class: "card" }, h("h2", {}, "Start a test"),
      h("p", {}, "Use Listening test above a list of results, or select individual calls first. Only calls with stored sound can take part."),
      editable ? h("div", { class: "acts" }, anchor("Choose calls in Search", link("search", { filters: { kind: "call", has: "audio" } }), { cls: "btn main" }),
        button("Use all calls", start)) : note("Editing is off. You can still read results.")),
    tests.length > 0 && h("section", { class: "card" }, h("h2", {}, "Your tests"),
      tests.map((test) => h("div", { class: "lt-line" },
        h("div", { class: "grow" }, h("b", {}, title(test)), h("p", { class: "quiet small" },
          [test.name && kinds[test.kind], full(test.made), test.archived && "Imported"].filter(Boolean).join(" · "))),
        progress(test), test.done < test.total && editable && anchor("Resume", url(test.id), { cls: "btn main" }),
        anchor("Results", url(test.id, "results"))))),
  ];
}

function setup(ctx, selection, { calls, models, versions }) {
  if (!calls) return note("There are no clear calls with stored sound in this list. ", anchor("Choose other calls", link("search")));
  const error = h("p", { class: "problem", role: "alert" });
  const options = h("fieldset");
  const start = h("button", { class: "btn main", type: "submit" }, "Start test");
  const kind = field("Test", { name: "kind", options: Object.entries(kinds), value: models.length >= 2 ? "transcript" : "sound",
    on: { change: draw } });
  function draw() {
    const type = $("select", kind).value;
    const audio = ["sound", "ratings"].includes(type);
    const choices = audio ? versions : models;
    const how = audio ? "Choose three versions" : type === "words" ? "Compare with these models after typing (optional)" : "Choose two to nine models";
    options.replaceChildren(h("legend", {}, how),
      h("div", { class: "acts" }, choices.map((name, i) => check(name, { name: "option", value: name,
        checked: i < (audio ? 3 : 2) }))),
      h("p", { class: "quiet small" }, audio ? "Up to two minutes per call. The viewer makes the filtered versions as you listen."
        : "Only calls with a reading from every selected model qualify. Identical readings share one choice."));
    start.disabled = type === "transcript" && models.length < 2;
    error.textContent = start.disabled ? "Too few models. Choose another test or select other calls." : "";
  }
  draw();
  async function submit(event) {
    event.preventDefault();
    if (start.disabled) return;
    const data = new FormData(event.currentTarget);
    const seed = data.get("seed");
    start.disabled = true;
    error.textContent = "";
    try {
      const saved = await send("POST", "/listening", { selection, kind: data.get("kind"), name: data.get("name"),
        size: Number(data.get("size")), seed: seed ? Number(seed) : undefined, options: data.getAll("option") });
      if (start.isConnected) ctx.go(url(saved.id), { replace: true });
    } catch (problem) {
      error.textContent = problem.message;
      start.disabled = false;
    }
  }
  return h("form", { class: "card", on: { submit } }, h("h2", {}, `Draw at random from ${calls} ${calls === 1 ? "call" : "calls"}`),
    h("div", { class: "controls" }, kind,
      field("Number of calls", { type: "number", name: "size", min: 1, max: Math.min(200, calls), required: true, value: Math.min(10, calls) }),
      field("Name (optional)", { name: "name", maxlength: 100 })), options,
    h("details", {}, h("summary", {}, "Repeat a draw"),
      field("Seed", { type: "number", min: 0, max: 4294967295, name: "seed", hint: "Leave blank for a new seed. Results include the seed." })),
    h("div", { class: "acts" }, start, error));
}

function undo(test, save) {
  return test.done > 0 && !test.archived && button("Undo last answer", () => save("undo"));
}

function question(view, test, save) {
  const { id, place, total, kind, texts, available } = test;
  const audio = ["sound", "ratings"].includes(kind);
  const vote = (verdict, more) => save("answer", { place, verdict, ...more });
  const skip = () => vote("skip");
  const footer = h("div", { class: "acts" }, button("Skip (S)", skip), undo(test, save),
    anchor("Show results", url(id, "results")));
  const heading = h("h2", { tabindex: -1 }, `${title(test)} · Call ${place} of ${total}`);
  const card = h("section", { class: "card" }, heading, progress(test));
  const keys = { s: skip };
  if (!audio) keys.n = () => vote("no_speech");
  view.shortcut = (key, exact) => keys[key]?.(exact);
  if (!available) {
    card.append(note("This call is unavailable. Try again after the search copy returns or skip it."), footer);
    return card;
  }
  const status = h("p", { class: "quiet small", role: "status" });
  const players = (audio ? names : ["Call"]).map((name, i) => h("audio", {
    controls: true, preload: "auto", "aria-label": audio ? `Sound ${name}` : name,
    src: `/api/v1${base(id)}/${place}/audio/${i+1}`,
    on: { error: () => { status.textContent = "Sound unavailable. Retry or skip this call."; },
      play: () => { last = i; players.forEach((other, n) => { if (i !== n) other.pause(); }); } },
  }));
  let last = 0;
  function play(index) {
    const player = players[index];
    if (!player.isConnected) return;
    if (player.error) player.load();
    player.currentTime = 0;
    player.play().catch((error) => {
      if (error.name !== "AbortError") status.textContent = "Press Play to hear the call.";
    });
  }
  keys.r = () => play(last);
  card.append(h("div", { class: "lt-sounds" }, players.map((player, i) => {
    keys[names[i].toLowerCase()] = () => play(i);
    return h("div", {}, audio && button(`Play ${names[i]}`, () => play(i)), player);
  })), h("div", { class: "acts" }, button("Replay (R)", keys.r, { icon: "play" }), status));
  if (kind === "transcript") {
    card.append(h("p", { class: "quiet" }, "Pick the closest words. Use a number for best, or Shift and the number for exact."));
    texts.forEach((text, i) => {
      const best = (exact = false) => vote("best", { choice: i, exact });
      keys[i+1] = best;
      card.append(h("div", { class: "lt-line" }, h("kbd", {}, i+1), h("p", { class: "grow" }, text || "No words"),
        button("Best", () => best(), { aria: `Best ${i+1}` }), button("Exact", () => best(true), { aria: `Exact ${i+1}` })));
    });
    keys["0"] = () => vote("none");
    card.append(h("div", { class: "acts" }, button("None right (0)", keys["0"]), button("No speech", keys.n, { tip: "N" })));
  } else if (kind === "words") {
    const box = field("What did you hear?", { rows: 4, maxlength: 4000, spellcheck: "false",
      hint: "Ctrl + Enter saves. Alt + R replays and Alt + S skips while typing." });
    const input = $("textarea", box);
    const submit = () => vote("words", { text: input.value });
    input.addEventListener("keydown", (event) => {
      if (event.isComposing || event.repeat) return;
      if ((event.ctrlKey || event.metaKey) && event.key === "Enter") submit();
      else if (event.altKey && ["r", "s"].includes(event.key.toLowerCase())) keys[event.key.toLowerCase()]();
      else return;
      event.preventDefault();
    });
    card.append(box, h("div", { class: "acts" }, button("Save words", submit, { cls: "main" }),
      button("No speech", keys.n)));
  } else {
    card.append(h("p", { class: "quiet" }, "Press A, B or C to listen. Pick with 1, 2 or 3. Use 0 for no difference."));
    const picks = {};
    const next = (i) => {
      if (kind === "sound") return i === null ? vote("same") : vote("best", { choice: i });
      const measure = !Object.hasOwn(picks, "comfort") ? "comfort" : "clarity";
      picks[measure] = i;
      if (measure === "clarity") return vote("ratings", picks);
      prompt.textContent = "Which is clearest?";
    };
    const prompt = h("h3", { "aria-live": "polite" }, kind === "sound" ? "Which sounds best?" : "Which is most comfortable?");
    const choices = names.map((name, i) => {
      keys[i+1] = () => next(i);
      return button(`${i+1} · ${name}`, keys[i+1]);
    });
    keys["0"] = () => next(null);
    card.append(prompt, h("div", { class: "acts" }, choices, button("No difference (0)", keys["0"])));
  }
  card.append(footer);
  view.begin = () => {
    ($("textarea", card) || heading).focus({ preventScroll: true });
    play(0);
  };
  return card;
}

function table(test, byGroup) {
  const rows = byGroup ? test.groups : test.models;
  const words = test.kind === "words";
  const headings = words ? ["Word errors", "Reference words", "Error rate"] : test.kind === "ratings" ?
    ["Comfort", "Clarity"] : test.kind === "sound" ? ["Best"] : ["Best", "Exact"];
  const first = ["sound", "ratings"].includes(test.kind) ? "Version" : "Model";
  const cols = [...(byGroup ? ["Mode", "Strength"] : []), first, "Calls", ...headings];
  return h("div", { class: "scroll" }, h("table", { class: "num", "aria-label": byGroup ? "By mode and strength" : "Totals" },
    h("thead", {}, h("tr", {}, cols.map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, rows.map((r) => {
      const values = words ? [r.errors, r.words, r.words ? `${(100*r.errors/r.words).toFixed(1)}%` : "No words"] :
        test.kind === "ratings" ? [r.comfort, r.clarity] : test.kind === "sound" ? [r.best] : [r.best, r.exact];
      return h("tr", {}, byGroup && [h("td", {}, r.mode), h("td", {}, r.strength)], h("th", { scope: "row" }, r.model),
        [r.offered, ...values].map((value) => h("td", {}, value)));
    }))));
}

function results(test, save) {
  const { id, done, total, rounds, seed } = test;
  const words = test.kind === "words";
  return h("section", { class: "card" }, h("h2", { tabindex: -1 }, `${title(test)} · Results`), progress(test),
    h("div", { class: "acts" }, done < total && anchor("Resume", url(id), { cls: "btn main" }), undo(test, save),
      h("a", { class: "btn", download: true, href: `/api/v1${base(id)}/results?export=1` }, "Export JSON"),
      h("span", { class: "quiet small" }, test.archived ? "Imported answers" : `Seed ${seed}`)),
    done !== rounds.length && note("Some calls are unavailable. Their answers are still saved and are left out of these results."),
    h("p", {}, Object.entries(test.verdicts).map(([key, n]) => `${labels[key]} ${n}`).join(" · ") || "No answers to show."),
    test.models.length > 0 && table(test, false),
    test.kind === "transcript" && h("p", { class: "quiet small" }, "Models that gave the same words share credit. Exact answers also count as best."),
    words && note("Word errors count missing, extra and replaced words against the words you typed. The comparison counts calls with fewer errors."),
    h("div", {}, h("p", {}, test.confidence[0]),
      test.confidence.length > 1 && h("details", {}, h("summary", {}, "More comparisons"),
        test.confidence.slice(1).map((message) => h("p", {}, message))),
      h("p", { class: "quiet small" }, "These estimates assume independent calls. Repeated speech can make a difference look more certain.")),
    test.groups.length > 0 && h("details", {}, h("summary", {}, "By mode and signal strength"), table(test, true)),
    rounds.length > 0 && h("details", {}, h("summary", {}, "Answers in test order"),
      rounds.map((r) => {
        const a = r.answer;
        const pick = (n) => n === null ? "No difference" : names[n];
        const answer = a.verdict === "ratings" ? `Comfort ${pick(a.comfort)} · Clarity ${pick(a.clarity)}` :
          a.verdict === "words" ? a.text : labels[a.verdict] + (a.exact ? " · Exact" : "");
        return h("article", {}, h("h3", {}, `${r.source_number ?? r.place} · ${r.mode} · ${answer}`),
          r.choices.map((c, i) => h("p", {}, a.choice === i && "Chosen · ", ["sound", "ratings"].includes(test.kind) ? names[i] : i+1,
            " · ", c.models.join(", "), c.text && ` · ${c.text}`)));
      })));
}

async function render(view, ctx) {
  const { id: [id] = [], selection: [selection] = [] } = ctx.filters;
  const body = h("div", { class: "lt" });
  const status = h("div", { role: "status" }, "Loading tests…");
  view.append(...ctx.head("Compare words or sound without seeing the names, or make a reference by ear.", (id || selection) && home()), body, status);
  const active = () => body.isConnected && !ctx.signal.aborted;
  let busy = false;
  view.shortcut = view.begin = null;
  const stop = () => body.querySelectorAll("audio").forEach((player) => player.pause());
  view.stop = stop;
  ctx.signal.addEventListener("abort", stop, { once: true });
  const read = (path) => get(path, {}, ctx.signal);
  const problem = (error) => status.replaceChildren(note(error.message, " ", button("Reload", ctx.reload)));
  try {
    if (selection) body.append(setup(ctx, selection, await read(`/listening/pool/${encodeURIComponent(selection)}`)));
    else if (!id) body.append(...list(await read("/listening")).filter(Boolean));
    else {
      const path = base(id);
      const reveal = ctx.tab === "results";
      let test = await read(path + (reveal ? "/results" : ""));
      if (!reveal && test.done === test.total) test = await read(path + "/results");
      if (!active()) return;
      async function save(action, answer) {
        if (busy || !active()) return;
        busy = true;
        status.textContent = "Saving…";
        try {
          await send("POST", `${path}/${action}`, { revision: test.revision, ...answer });
          if (active()) {
            if (reveal) ctx.go(url(id), { replace: true });
            else ctx.reload();
          }
        } catch (error) {
          busy = false;
          if (active()) problem(error);
        }
      }
      if (reveal || test.rounds) {
        body.append(results(test, save));
        // The last question has gone. Keep a listener who moved elsewhere in place.
        if (!reveal && [document.body, $("h1", view)].includes(document.activeElement)) $("h2", body).focus();
      } else {
        body.append(question(view, test, save));
        document.addEventListener("keydown", (event) => {
          if (!active() || event.defaultPrevented || event.repeat || event.isComposing || event.metaKey || event.altKey ||
              event.ctrlKey || $("dialog[open]") || event.target.closest("input, select, textarea, #panel, #player")) return;
          const key = event.code.startsWith("Digit") ? event.code.slice(-1) : event.key.toLowerCase();
          if (singleKeysEnabled() && /^[0-9rsabcn]$/.test(key)) {
            event.preventDefault();
            view.shortcut(key, event.shiftKey);
          }
        }, { signal: ctx.signal });
        view.begin?.();
      }
    }
    status.textContent = "";
  } catch (error) {
    if (active()) problem(error);
  }
}

export default { title: "Listening tests", styles: true, render, leave: (view) => view.stop?.(), resume: (_, ctx) => ctx.reload() };

// The test URL is stable. Progress and the secret order belong to the edit store.
import { choose } from "../actions/listening.js";
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { $, h } from "../core/dom.js";
import { edited, turn } from "../core/editing.js";
import { anchor, badge, button, check, field, note } from "../core/parts.js";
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

function leaderboard() {
  const body = h("div");
  const rate = (n, total) => total ? `${(100*n/total).toFixed(1)}% (${n}/${total})` : "No data";
  const show = button("Show model leaderboard", async () => {
    show.disabled = true;
    try {
      const { models } = await get("/listening/leaderboard");
      if (!models.length) {
        body.replaceChildren(note("No typed references or direct transcript choices to compare yet."));
        return;
      }
      const columns = ["Model", "Version", "Word error rate", "Win rate"];
      body.replaceChildren(h("div", { class: "scroll" }, h("table", { class: "num", "aria-label": "Model leaderboard" },
        h("thead", {}, h("tr", {}, columns.map((name) => h("th", { scope: "col" }, name)))),
        h("tbody", {}, models.map((r) => h("tr", {}, h("th", { scope: "row" }, r.model), h("td", {}, r.version),
          h("td", {}, rate(r.errors, r.words)), h("td", {}, rate(r.wins, r.decisions))))))),
      note("Errors per typed word. Wins per choice between different transcripts, with equal credit for identical readings. Tests may use different calls."));
    } catch (error) {
      body.replaceChildren(note(error.message));
      show.disabled = false;
    }
  });
  return h("section", { class: "card" }, h("h2", {}, "Across tests"),
    h("p", {}, "Reveals models from answered calls, including unfinished tests."), show, body);
}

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
    tests.some((test) => !test.archived && test.done && ["words", "transcript"].includes(test.kind)) && leaderboard(),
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
      h("p", { class: "quiet small" }, audio ? "Up to two minutes per call. The viewer makes the filtered versions as you listen." +
        (versions.includes("DPDFNet2") ? " DPDFNet2 needs analogue calls with cleaned copies already made." : "")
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

function wordDiff(reference, text) {
  const before = reference ? reference.split(" ") : [];
  const after = text ? text.split(" ") : [];
  const [rows, cols] = [before.length + 1, after.length + 1];
  // Keep unusually long model output from blocking the listening controls.
  if (rows * cols > 1_000_000) return [text, h("small", { class: "quiet" }, " (Too long to highlight)")];
  const costs = new Uint32Array(rows * cols);
  for (let j = 1; j < cols; j++) costs[j] = j;
  for (let i = 1; i < rows; i++) {
    costs[i * cols] = i;
    for (let j = 1; j < cols; j++) {
      const k = i * cols + j;
      costs[k] = Math.min(costs[k - cols] + 1, costs[k - 1] + 1,
        costs[k - cols - 1] + Number(before[i - 1] !== after[j - 1]));
    }
  }
  const words = [];
  for (let i = before.length, j = after.length; i || j;) {
    const k = i * cols + j;
    const from = before[i - 1], to = after[j - 1];
    // Use a replacement for one changed word, rather than marking both neighbours.
    if (i && j && costs[k] === costs[k - cols - 1] + Number(from !== to)) {
      words.push(from === to ? to : h("span", {}, h("del", {}, from), " → ", h("ins", {}, to)));
      i--;
      j--;
    } else if (i && costs[k] === costs[k - cols] + 1) {
      words.push(h("del", {}, from));
      i--;
    } else {
      words.push(h("ins", {}, to));
      j--;
    }
  }
  if (!text) words.unshift("(No words)");
  return words.reverse().flatMap((word, i) => i ? [" ", word] : [word]);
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
  let last = 0;
  const players = (audio ? names : ["Call"]).map((name, i) => h("audio", {
    controls: true, tabindex: 0, preload: "auto", hidden: i !== 0, "aria-label": audio ? `Sound ${name}` : name,
    src: `/api/v1${base(id)}/${place}/audio/${i+1}`,
    on: { error: () => {
      if (last === i) status.textContent = "Sound unavailable. Retry or skip this call.";
    } },
  }));
  const switches = audio ? names.map((name, i) => {
    keys[name.toLowerCase()] = () => play(i);
    return button(`Play ${name}`, keys[name.toLowerCase()], { pressed: i === last });
  }) : [];
  function play(index, restart = false) {
    const player = players[index];
    if (!player.isConnected) return;
    const previous = players[last];
    const retry = Boolean(player.error);
    if (player !== previous) previous.pause();
    const time = restart ? 0 : previous.currentTime;
    if (player !== previous) {
      previous.hidden = true;
      switches[last].setAttribute("aria-pressed", "false");
      last = index;
      player.hidden = false;
      switches[last].setAttribute("aria-pressed", "true");
    }
    status.textContent = "";
    if (retry) player.load();
    // Before metadata, currentTime sets the position to use when the clip loads.
    if (restart || player !== previous || retry) player.currentTime = Math.min(time, player.duration || Infinity);
    player.play().catch((error) => {
      if (player.isConnected && index === last && !player.error && error.name !== "AbortError") {
        status.textContent = "Press Play to hear the call.";
      }
    });
  }
  keys[" "] = () => players[last].paused ? play(last) : players[last].pause();
  keys.r = () => play(last, true);
  if (audio) card.append(h("div", { class: "acts", role: "group", "aria-label": "Sound versions" }, switches));
  card.append(...players);
  const playback = h("div", { class: "acts" }, button("Replay (R)", keys.r, { icon: "play" }));
  card.append(playback, status);
  if (kind === "transcript") {
    card.append(h("p", { class: "quiet" }, "Pick the closest words. Use a number for best, or Shift and the number for exact."));
    if (texts.length > 1) card.append(h("p", { class: "quiet small" },
      "Changes are shown against option 1, not a known correct reading. Added words are underlined; missing words are crossed out. An arrow shows a replacement."));
    texts.forEach((text, i) => {
      const best = (exact = false) => vote("best", { choice: i, exact });
      keys[i+1] = best;
      card.append(h("div", { class: "lt-line" }, h("kbd", {}, i+1),
        h("p", { class: "grow" }, i === 0 ? text || "No words" : wordDiff(texts[0], text)),
        button("Best", () => best(), { aria: `Best ${i+1}` }), button("Exact", () => best(true), { aria: `Exact ${i+1}` })));
    });
    keys["0"] = () => vote("none");
    card.append(h("div", { class: "acts" }, button("None right (0)", keys["0"]), button("No speech", keys.n, { tip: "N" })));
  } else if (kind === "words") {
    const [player] = players;
    keys.rewind = () => {
      player.currentTime = Math.max(0, player.currentTime - 3);
      return true;
    };
    playback.append(button("−3 s", keys.rewind, { aria: "Rewind 3 seconds", tip: "Alt + Left" }),
      field("Playback speed", { value: 1, options: [0.5, 0.75, 1, 1.25, 1.5].map((rate) => [rate, `${rate}×`]),
        on: { change: (event) => { player.defaultPlaybackRate = player.playbackRate = Number(event.target.value); } } }));
    const box = field("What did you hear?", { rows: 4, maxlength: 4000, spellcheck: "false",
      hint: "Ctrl + Enter saves. Alt + Left rewinds 3 seconds, Alt + R replays and Alt + S skips while typing." });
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
      picked.replaceChildren(badge(`Comfort: ${i === null ? "No difference" : names[i]}`));
      prompt.textContent = "Which is clearest?";
    };
    const prompt = h("h3", { "aria-live": "polite" }, kind === "sound" ? "Which sounds best?" : "Which is most comfortable?");
    const picked = h("div", { class: "lt-first-pick", role: "status" });
    const choices = names.map((name, i) => {
      keys[i+1] = () => next(i);
      return button(`${i+1} · ${name}`, keys[i+1]);
    });
    keys["0"] = () => next(null);
    card.append(kind === "ratings" ? h("div", { class: "acts lt-prompt" }, prompt, picked) : prompt,
      h("div", { class: "acts" }, choices, button("No difference (0)", keys["0"])));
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

function benchmark(test) {
  const path = `/api/v1${base(test.id)}/benchmark`;
  const download = h("a", { class: "btn", href: path, download: true }, "Download benchmark ZIP");
  const modes = [...new Set(test.rounds.filter((r) => r.reference).map((r) => r.mode))];
  const controls = h("div", { class: "controls" },
    field("Radio mode", { name: "mode", options: [["", "All modes"], ...modes.map((name) => [name, name])] }),
    field("Minimum SNR (dB)", { name: "min_snr", type: "number", step: "any" }),
    field("Maximum SNR (dB)", { name: "max_snr", type: "number", step: "any" }));
  controls.addEventListener("input", () => {
    const query = new URLSearchParams();
    for (const el of controls.querySelectorAll("input, select")) if (el.value) query.set(el.name, el.value);
    download.href = `${path}?${query}`;
  });
  return h("details", {}, h("summary", {}, "Export benchmark"),
    note("Keep this private. It includes original audio and verified words. A signal limit excludes unknown strengths."), controls, download);
}

function promotion(test) {
  const status = h("span", { role: "status" });
  const promote = button("Promote verified references to call corrections", async () => {
    promote.disabled = true;
    try {
      const { count, change } = await send("POST", `${base(test.id)}/promote`, { revision: test.revision });
      status.textContent = `${count} transcripts corrected. Existing corrections were kept. `;
      if (change) {
        edited();
        status.append(button("Undo corrections", async () => {
          const reply = await turn(change, "undo", status);
          if (!reply?.counts) return;
          status.textContent = reply.counts.held ? "Some corrections changed later. Check edit history." : "Corrections undone.";
          promote.disabled = false;
        }));
      }
    } catch (error) {
      status.textContent = error.message;
      promote.disabled = false;
    }
  });
  return h("div", { class: "acts" }, promote, status);
}

function callLinks({ key, recording: rec, place }) {
  if (!key || !rec) return null;
  const audio = h("audio", { controls: true, hidden: true, preload: "none", "aria-label": `Call ${place}`,
    src: `/api/v1/items/${encodeURIComponent(key)}/audio?recording=${encodeURIComponent(rec)}` });
  const status = h("span", { role: "status" });
  const replay = button("Replay call", () => {
    audio.closest(".lt").querySelectorAll("audio").forEach((other) => other.pause());
    audio.hidden = false;
    audio.currentTime = 0;
    status.textContent = "";
    audio.play().catch(() => { status.textContent = "Call audio unavailable."; });
  });
  return h("div", {}, h("div", { class: "acts" },
    anchor("Open call", link("calls", { item: { key, rec } })), replay, status), audio);
}

function results(test, save) {
  const { id, done, total, rounds, seed } = test;
  const words = test.kind === "words";
  return h("section", { class: "card" }, h("h2", { tabindex: -1 }, `${title(test)} · Results`), progress(test),
    h("div", { class: "acts" }, done < total && anchor("Resume", url(id), { cls: "btn main" }), undo(test, save),
      h("a", { class: "btn", download: true, href: `/api/v1${base(id)}/results?export=1` }, "Export JSON"),
      h("span", { class: "quiet small" }, test.archived ? "Imported answers" : `Seed ${seed}`)),
    !test.archived && rounds.some((r) => r.reference) && [test.editable && promotion(test), benchmark(test)],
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
          callLinks(r),
          r.choices.map((c, i) => h("p", {}, a.choice === i && "Chosen · ", ["sound", "ratings"].includes(test.kind) ? names[i] : i+1,
            " · ", c.models.join(", "), r.reference ? [" · ", wordDiff(r.reference, c.text)] : c.text && ` · ${c.text}`)));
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
        // Claim Space before the queue shortcut, but leave native controls to the browser.
        document.addEventListener("keydown", (event) => {
          if (event.key !== " " || event.defaultPrevented || event.isComposing || event.metaKey || event.ctrlKey ||
              event.altKey || !active() || !singleKeysEnabled() || $("dialog[open]")) return;
          if (event.target.isContentEditable || event.target.closest(
            "#panel, #player, button, a, summary, input, select, textarea, audio, [tabindex='0']")) return;
          event.preventDefault();
          if (!event.repeat) view.shortcut(" ");
        }, { capture: true, signal: ctx.signal });
        document.addEventListener("keydown", (event) => {
          if (!active() || event.defaultPrevented || event.repeat || event.isComposing || event.metaKey ||
              event.ctrlKey || $("dialog[open]") || event.target.closest("#panel, #player")) return;
          if (event.altKey) {
            if (!event.shiftKey && event.key === "ArrowLeft" && body.contains(event.target) &&
                view.shortcut("rewind")) event.preventDefault();
            return;
          }
          if (event.target.closest("input, select, textarea")) return;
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

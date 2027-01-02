import { get } from "./api.js";
import { h, styles } from "./dom.js";

const NUMBERS = new Set(["freq", "snr", "level", "width", "length"]);
const LISTS = new Set(["type", "kind", "check", "receiver", "recording", "decoder", "frame", "modulation", "signal_group", "role", "transcript_state", "protection"]);
const SIGNS = [":", ">=", "<=", ">", "<", "="];
const MOST = 30;
// Older viewers publish the filter names and fields but not the enum values.
const ENUMS = {
  kind: ["call", "message", "frame", "signal"], check: ["passed", "failed", "none"],
  has: ["audio", "note", "tag", "favourite", "correction", "position", "transcript", "clip", "name", "raw", "readings"],
  encrypted: ["yes", "no"], routine: ["yes", "no"],
  protection: ["clear", "default_key", "obfuscated", "scrambled", "access_restricted", "encrypted"],
};
const NAMED = /^([a-z][\w.-]*)(:|>=|<=|=|>|<)/i;
const HOUR = 3_600_000;
let serial = 0;

function cached(load, lifetime) {
  let reply, expires = 0;
  return () => {
    const now = Date.now();
    if (!reply || now >= expires) {
      expires = now + lifetime;
      reply = load().catch(() => {
        expires = Date.now() + 10_000;
        return null; // Leave the input usable and do not retry on every keystroke.
      });
    }
    return reply;
  };
}

const fields = cached(() => get("/search/fields"), Infinity);
const tags = cached(async () => (await get("/edits/tags")).tags, 30_000);
const identities = cached(async () => {
  const end = (Math.floor(Date.now() / HOUR) + 1) * HOUR;
  const from = new Date(end - 7 * 24 * HOUR).toISOString();
  const to = new Date(end).toISOString();
  const reply = await get("/summary/identities", { from, to, limit: 100 });
  return reply.identities.map(({ identity }) => identity);
}, 60_000);

function tokenAt(text, caret) {
  // Walk complete tokens so whitespace and parentheses inside quotes stay literal.
  const tokens = text.matchAll(/(?:[^\s()"]+|"[^"]*(?:"|$))+/g);
  const types = new Set();
  let token;
  for (const { 0: word, index: start } of tokens) {
    const end = start + word.length;
    if (start < caret && caret <= end) token = { start, end, before: text.slice(start, caret) };
    else if (/^type[:=]/i.test(word)) {
      for (const type of word.slice(5).replace(/^"|"$/g, "").toLowerCase().split(",")) types.add(type);
    }
  }
  return token && { ...token, types };
}

export function keys(prefix, using, { names, types = {}, exact }) {
  const qualified = prefix.startsWith("field.");
  const preferred = new Map();
  for (const type of using) {
    if (!Object.hasOwn(types, type)) continue;
    for (const field of types[type]) {
      if (!preferred.has(field)) preferred.set(field, []);
      preferred.get(field).push(type);
    }
  }
  const builtIn = qualified ? [] : names.flatMap((name) =>
    (NUMBERS.has(name) ? SIGNS : [":"]).map((sign) => ({ value: name + sign })));
  const fields = [...new Set([...preferred.keys(), ...exact])].flatMap((name) => {
    const fieldOnly = qualified || names.includes(name);
    const head = `${fieldOnly ? "field." : ""}${name}`;
    const detail = preferred.get(name)?.join(", ");
    return ["=", ">=", "<=", ">", "<"].map((sign) => {
      // A bare decoder field accepts only ":" or "=". Numeric comparisons need "field.".
      const value = (fieldOnly || sign === "=" ? head : `field.${name}`) + sign;
      return {
        value,
        detail,
        matches: value.startsWith(prefix)
          || (!qualified && !names.includes(name) && value.startsWith(`field.${prefix}`)),
      };
    });
  });
  return [
    ...builtIn.filter(({ value }) => value.startsWith(prefix)),
    ...fields.filter(({ matches }) => matches).map(({ matches, ...row }) => row),
  ];
}

async function choices(text, token) {
  const minus = token.before.startsWith("-") ? "-" : "";
  const prefix = token.before.slice(minus.length);
  const named = NAMED.exec(prefix);
  if (!named) {
    if (!/^[a-z][\w.-]*$/i.test(prefix)) return [];
    const schema = await fields();
    return schema ? keys(prefix.toLowerCase(), token.types, schema)
      .map(({ value, detail }) => ({ value: minus + value, detail, key: true })) : [];
  }
  const [, rawName, sign] = named;
  const name = rawName.toLowerCase();
  const rest = prefix.slice(named[0].length);
  if ((sign === ">" || sign === "<") && !rest && (NUMBERS.has(name) || name.startsWith("field."))) {
    return [{ value: `${minus}${named[0]}=`, key: true }];
  }
  if (sign !== ":" && sign !== "=") return [];
  const quoted = rest.startsWith('"');
  const partial = rest.replace(/^"|"$/g, "");
  if (partial.includes('"')) return [];
  let head = minus + named[0];
  let { end } = token;
  let needle = partial.toLowerCase();
  if (!quoted && LISTS.has(name)) {
    // Keep the other members of a comma list, including those after the caret.
    const last = partial.lastIndexOf(",") + 1;
    head += partial.slice(0, last);
    needle = needle.slice(last);
    const next = text.slice(token.start + token.before.length, end).indexOf(",");
    if (next >= 0) end = token.start + token.before.length + next;
  }

  let found;
  if (name === "tag") {
    found = ((await tags()) || []).map(({ name }) => ({ value: name }));
  } else if (name === "id") {
    found = ((await identities()) || []).map(({ id, value, name }) => ({ value: id, detail: name || value, aliases: [value, name] }));
  } else {
    const schema = await fields();
    const enums = schema?.enums;
    const values = enums && Object.hasOwn(enums, name) ? enums[name]
      : name === "type" ? Object.keys(schema?.types || {})
        : Object.hasOwn(ENUMS, name) ? ENUMS[name] : [];
    found = values.map((value) => ({ value }));
  }
  return found.flatMap(({ value, detail, aliases = [] }) => {
    if (![value, ...aliases].some((one) => one?.toLowerCase().startsWith(needle))) return [];
    // Neither query grammar accepts an embedded double quote. A backslash is literal.
    if (/["\r\n]/.test(value)) return [];
    const literal = name !== "id" && (quoted || /[\s()]/.test(value)) ? `"${value}"` : value;
    return [{ value: head + literal, detail, end, fromCatalogue: name === "tag" || name === "id" }];
  });
}

/** Attach a query combobox to a Search-style input without changing its form or submit handler. */
export function completeQuery(box, signal) {
  if (signal?.aborted) return;
  styles("core/search-complete.css");
  const id = `query-suggestions-${++serial}`;
  const list = h("span", { id, role: "listbox", "aria-label": "Query suggestions", class: "query-suggestions", "data-replay-exclude": "", hidden: true });
  const wrap = h("span", { class: "query-complete" });
  const label = box.parentElement?.matches("label.fld") && box.parentElement.firstElementChild;
  if (label && !box.hasAttribute("aria-label") && !box.hasAttribute("aria-labelledby")) {
    // The dynamic popup lives inside the label; only its caption names the input.
    label.id ||= `${id}-label`;
    box.setAttribute("aria-labelledby", label.id);
  }
  box.before(wrap);
  wrap.append(box, list);
  box.setAttribute("role", "combobox");
  box.setAttribute("aria-autocomplete", "list");
  box.setAttribute("aria-controls", id);
  box.setAttribute("aria-expanded", "false");
  let asked, shown, active = -1, composing = false, dismissed;

  function close() {
    shown = undefined;
    active = -1;
    list.hidden = true;
    list.replaceChildren();
    box.removeAttribute("aria-activedescendant");
    box.setAttribute("aria-expanded", "false");
  }

  function current({ text, caret }) {
    return !signal?.aborted && !box.disabled && document.activeElement === box && box.value === text
      && box.selectionStart === caret && box.selectionEnd === caret;
  }

  async function suggest(force = false) {
    const text = box.value, caret = box.selectionEnd;
    const mine = { text, caret };
    if (composing || !current(mine)) {
      asked = undefined;
      close();
      return;
    }
    if (!force && text === asked?.text && caret === asked.caret) return;
    asked = mine;
    dismissed = undefined;
    close();
    const token = tokenAt(text, caret);
    if (!token) return;
    try {
      const options = (await choices(text, token))
        .filter(({ value, end = token.end }) => text.slice(token.start, end) !== value)
        .slice(0, MOST);
      if (asked !== mine || !current(mine) || !options.length) return;
      shown = { ...mine, token, options };
      list.replaceChildren(...options.map(({ value, detail }, i) => h("span", {
        role: "option", id: `${id}-${i}`, "data-index": i, "aria-selected": "false",
      }, value, detail && h("small", {}, ` · ${detail}`))));
      const edge = box.getBoundingClientRect();
      const below = window.innerHeight - edge.bottom;
      list.classList.toggle("above", below < 220 && edge.top > below);
      list.hidden = false;
      list.scrollTop = 0;
      box.setAttribute("aria-expanded", "true");
    } catch {
      // Invalid or unavailable metadata must not get in the way of ordinary search.
    }
  }

  function choose(index) {
    if (!shown || !current(shown)) return;
    const { token, options } = shown;
    const { value, end = token.end, key, fromCatalogue } = options[index];
    if (box.maxLength >= 0 && box.value.length - (end - token.start) + value.length > box.maxLength) return;
    close();
    // Mark before inserting the choice. Keep the mark because editing or undo can retain the value.
    if (fromCatalogue) box.setAttribute("data-replay-exclude", "");
    box.setRangeText(value, token.start, end, "end");
    // Let Search and the edit forms clear errors and invalidate any previous preview.
    asked = key ? undefined : { text: box.value, caret: box.selectionEnd };
    box.dispatchEvent(new Event("input", { bubbles: true }));
  }

  const listen = (type, run) => box.addEventListener(type, run, { signal });
  for (const type of ["focus", "input", "click", "select", "selectionchange"]) listen(type, () => suggest());
  listen("keyup", ({ key }) => {
    if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(key)) suggest();
  });
  listen("compositionstart", () => { composing = true; asked = undefined; close(); });
  listen("compositionend", () => { composing = false; suggest(); });
  listen("blur", () => { asked = dismissed = undefined; close(); });
  listen("keydown", (event) => {
    if (composing || event.isComposing || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    const { key } = event;
    if (key === "Escape") {
      if (shown) {
        event.preventDefault();
        dismissed = shown;
      }
      asked = { text: box.value, caret: box.selectionEnd }; // invalidate a pending answer too
      close();
    } else if ((key === "ArrowDown" || key === "ArrowUp") && shown && current(shown)) {
      event.preventDefault();
      list.children[active]?.setAttribute("aria-selected", "false");
      active = key === "ArrowDown" ? (active + 1) % shown.options.length
        : active <= 0 ? shown.options.length - 1 : active - 1;
      const row = list.children[active];
      row.setAttribute("aria-selected", "true");
      box.setAttribute("aria-activedescendant", row.id);
      row.scrollIntoView({ block: "nearest" });
    } else if (key === "ArrowDown" && dismissed && current(dismissed)) {
      event.preventDefault();
      suggest(true);
    } else if (key === "Enter") {
      if (active >= 0 && shown && current(shown)) {
        event.preventDefault();
        choose(active);
      } else {
        asked = { text: box.value, caret: box.selectionEnd }; // Leave an unselected Enter to the form.
        close();
      }
    }
  });
  list.addEventListener("mousedown", (event) => event.preventDefault(), { signal });
  list.addEventListener("click", (event) => {
    const item = event.target.closest('[role="option"]');
    if (item) {
      event.preventDefault();
      choose(Number(item.dataset.index));
    }
  }, { signal });
  signal?.addEventListener("abort", close, { once: true });
}

// Native suggestions complete the last query token, not the words already typed.
import { get } from "../core/api.js";
import { h } from "../core/dom.js";

const NUMBERS = new Set(["freq", "snr", "level", "width", "length"]);
const SIGNS = [":", ">=", "<=", ">", "<", "="];
const MOST = 30;
let fields;

function readFields() {
  fields ??= get("/search/fields").catch((error) => {
    fields = undefined;
    throw error;
  });
  return fields;
}

function completions(token, { names, exact }) {
  const named = (name) => (NUMBERS.has(name) ? SIGNS : [":"]).map((sign) => name + sign);
  const own = (name) => `field.${name}=`;
  if (token.startsWith("field.")) return exact.map(own);
  return [...names.flatMap(named), ...exact.map((name) => names.includes(name) ? own(name) : `${name}=`)];
}

/** Attach a private datalist to a mounted search box, including the header's box. */
export function completeQuery(box, signal) {
  const id = `${box.id}-suggestions`;
  const list = h("datalist", { id });
  box.after(list);
  box.setAttribute("list", id);
  let version = 0;
  let tags;

  async function suggest() {
    const mine = ++version;
    list.replaceChildren();
    if (box.selectionEnd !== box.value.length) return;
    // Only spaces outside quotes separate terms. Keep an unfinished quoted tag intact.
    const text = box.value;
    let start = 0;
    let inQuotes = false;
    for (let i = 0; i < text.length; i++) {
      if (text[i] === '"') inQuotes = !inQuotes;
      else if (!inQuotes && /\s/.test(text[i])) start = i + 1;
    }
    const before = text.slice(0, start);
    const token = text.slice(start);
    if (!token) return;
    const lookup = token.toLowerCase();
    try {
      let options;
      const tag = /^(tag[:=])"?([^"]*)$/i.exec(token);
      if (tag) {
        const [, prefix, partial] = tag;
        tags ??= get("/edits/tags", {}, signal);
        const found = (await tags).tags;
        options = found.filter(({ name }) => !name.includes('"') && name.toLowerCase().startsWith(partial.toLowerCase()))
          .map(({ name }) => {
            const quoted = token.includes('"') || /\s/.test(name);
            const value = before + prefix + (quoted ? `"${name}"` : name);
            // Also match the unquoted prefix when the completed value needs quotes.
            return [value, quoted && !token.includes('"') ? before + prefix + name : undefined];
          });
      } else {
        if (!/^[a-z][\w.-]*(?:[:=]|[<>]=?)?$/.test(lookup)) return;
        options = completions(lookup, await readFields()).filter((value) => value.startsWith(lookup))
          .map((value) => [before + value]);
      }
      if (mine !== version || signal?.aborted || !box.isConnected) return;
      list.replaceChildren(...options.slice(0, MOST).map(([value, label]) => h("option", { value, label })));
    } catch {
      // Plain search remains available if suggestions cannot be loaded.
    }
  }

  box.addEventListener("focus", () => {
    tags = undefined;
    readFields().catch(() => {});
    suggest();
  }, { signal });
  box.addEventListener("input", suggest, { signal });
  box.addEventListener("blur", () => { version++; }, { signal });
}

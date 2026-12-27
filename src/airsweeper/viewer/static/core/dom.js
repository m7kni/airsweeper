// Build elements. Text is always text, so decoded data can never become markup.
// The content policy refuses style attributes, so "style" is set through the element.
export const $ = (query, from = document) => from.querySelector(query);
export const $$ = (query, from = document) => [...from.querySelectorAll(query)];

function fill(node, props, children) {
  for (const [name, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (name === "on") for (const [type, run] of Object.entries(value)) node.addEventListener(type, run);
    else if (name === "style") for (const [key, v] of Object.entries(value)) node.style.setProperty(key, v);
    else node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter((c) => c !== undefined && c !== null && c !== false));
  return node;
}

/** h("a", {class: "btn", href, on: {click}}, "text", node) */
export const h = (tag, props, ...children) => fill(document.createElement(tag), props, children);

export const svg = (tag, props, ...children) =>
  fill(document.createElementNS("http://www.w3.org/2000/svg", tag), props, children);

const loaded = new Map();

/** Load a style file once. The path starts at the static folder, such as "screens/calls.css". */
export function styles(path) {
  if (!loaded.has(path)) {
    loaded.set(path, new Promise((done) => {
      const href = new URL(`../${path}`, import.meta.url).href;
      document.head.append(h("link", { rel: "stylesheet", href, on: { load: done, error: done } }));
    }));
  }
  return loaded.get(path);
}

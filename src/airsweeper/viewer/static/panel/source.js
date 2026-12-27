// Where the item came from. No path of a file is here, and the server never sends one.
import { h } from "../core/dom.js";
import { about, line, lines, show } from "./shared/item.js";

export default {
  title: "Source",
  fold: true,
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found) return null;
    const { source, runs, setup } = found;
    return h("div", {}, lines(source),
      h("dl", {}, line("Item key", show({ value: found.key }))),
      runs.length ? runs.map((run) => [h("h3", {}, "Import run"), lines(run)]) : h("p", { class: "quiet" }, "The import run is not known."),
      setup.length > 0 && [h("h3", {}, "Receiver settings"), lines(setup)]);
  },
};

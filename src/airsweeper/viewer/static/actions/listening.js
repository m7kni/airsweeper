// Keep the list marker and conversation expansion used by the results on screen.
import { link } from "../core/address.js";
import { send } from "../core/api.js";
import { question } from "../core/results.js";
import { go } from "../core/router.js";
import { toast } from "../core/toast.js";

export async function choose({ items, address, marker, freeze }) {
  const here = location.hash;
  try {
    const body = items ? { items: items.map(({ key, rec }) => ({ key, recording: rec })) } :
      { ...question(address.filters), marker, conversations: freeze === "/calls/conversations/freeze" };
    const { selection } = await send("POST", "/listening/pool", body);
    if (location.hash === here) go(link("listening", { filters: { selection } }));
  } catch (error) {
    toast(error.message);
  }
}

export default {
  label: () => "Listening test",
  applies: ({ address, playable }) => playable ?? (["search", "identity", "calls"].includes(address.screen)
    && (!address.filters.kind || address.filters.kind.includes("call"))),
  run: choose,
};

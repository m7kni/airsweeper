// Conversations as a list: what core/results.js needs to show one card for each of them.
import { playButton } from "../panel/conversation.js";
import { transcriptScore } from "../panel/shared/transcript-quality.js";
import { h } from "./dom.js";
import { count, mhz, seconds } from "./format.js";
import { badge, chip, protectionBadge } from "./parts.js";
import { reasons } from "./results.js";
import { itemRow } from "./rows.js";
import { possible } from "./suggestions.js";
import { date, time } from "./time.js";

const calls = (n) => `${count(n)} ${n === 1 ? "call" : "calls"}`;
const called = (who) => who.name || who.value;

function title({ speakers, more_speakers: more }) {
  if (!speakers.length) return "Speaker not known";
  const all = speakers.map(called);
  if (more) return `${all.join(", ")} and ${count(more)} more`;
  return all.length > 1 ? `${all.slice(0, -1).join(", ")} and ${all.at(-1)}` : all[0];
}

/** The text with the word that was found marked in it. The server counts whole characters. */
function marked({ text, at }) {
  if (!at) return text;
  const all = Array.from(text);
  const part = (...edges) => all.slice(...edges).join("");
  return [part(0, at[0]), h("mark", {}, part(...at)), part(at[1])];
}

const words = (label, text) => h("span", { class: "words" }, h("small", {}, label), text);
const members = (row) => row.members.map(({ key, recording }) => ({ key, rec: recording }));

/** filtered: something was searched for, so a card also says how many of its calls fit. */
export const conversations = (filtered) => ({
  path: "/calls/conversations",
  one: ["conversation", "conversations"],
  fresh: ["conversation with new calls", "conversations with new calls"],
  freeze: "/calls/conversations/freeze",
  title,
  picks: members,
  picked: (n) => `, ${calls(n)}`,
  row(row, extra) {
    const item = { key: row.key, rec: row.recording };
    const { first_words: first, found } = row;
    const score = !row.encrypted && transcriptScore(row.transcript);
    return itemRow({
      item,
      cls: "conv",
      members: members(row),
      icon: row.encrypted ? "lock" : row.protection === "default_key" ? "key" : "call",
      title: title(row),
      sub: [
        row.to && h("b", {}, called(row.to)),
        row.freq_hz !== null && h("span", { class: "freq" }, mhz(row.freq_hz)),
        row.channel_name && h("span", { class: "channel-name" }, row.channel_name),
        row.suggestion && h("span", { class: "tag suggestion" }, possible(row.suggestion.label)),
        row.title,
        filtered && row.calls > 1 ? `${count(row.matching)} of ${calls(row.calls)} ${row.matching === 1 ? "matches" : "match"}` : calls(row.calls),
        row.seconds > 0 && seconds(row.seconds),
        protectionBadge(row.protection || (row.encrypted ? "encrypted" : "clear"), {
          headerOnly: row.header_only, keySource: row.key_source,
        }),
        !row.encrypted && row.some_encrypted && badge("Partly encrypted", { icon: "lock" }),
        ...row.tags.map((tag) => chip(tag)),
        ...reasons(row),
      ].filter(Boolean),
      more: [
        first && words("First words: ", found?.text === first ? marked(found) : first),
        found && found.text !== first && words("Found: ", marked(found)),
        score && words("Opening call: ", score),
      ].filter(Boolean),
      time: time(row.start),
      day: date(row.start),
      after: row.sound && playButton(item, title(row).slice(0, 60)),
      ...extra,
    });
  },
});

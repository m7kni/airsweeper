"""The choices as heard, and the evidence for a preference or a word error."""

from __future__ import annotations

import math
import re
import subprocess
from collections import Counter, defaultdict
from itertools import combinations
from typing import Any

from airsweeper import diagnostics
from airsweeper.viewer.errors import Problem

Row = dict[str, Any]
VERSIONS = ("Original", "Less rumble", "Less hiss", "Voice band")
CLEANED = "DPDFNet2"


def normal(text: str) -> str:
    """Remove punctuation and capitalisation clues. Keep decimal points and apostrophes."""
    return " ".join(re.findall(r"\w+(?:\.(?=\d)\w+|'\w+)*", text.casefold().replace("\u2019", "'")))


def _errors(reference: list[str], text: str) -> int:
    """Minimum single-word insertions, deletions and substitutions, with one row of memory."""
    previous = list(range(len(reference) + 1))
    for at, word in enumerate(text.split(), 1):
        row = [at]
        for n, expected in enumerate(reference):
            row.append(min(row[n] + 1, previous[n + 1] + 1, previous[n] + (word != expected)))
        previous = row
    return previous[-1]


def answer(asked: Row, kind: str, choices: list[Row]) -> Row:
    """Save only judgements. The page never supplies the mapping to a model."""
    verdict = asked.get("verdict")
    given = asked.keys() - {"verdict", "revision", "place"}
    plain = {
        "ratings": ("skip",),
        "sound": ("skip", "same"),
        "transcript": ("skip", "no_speech", "none"),
        "words": ("skip", "no_speech"),
    }[kind]
    if not given and verdict in plain:
        return {"verdict": verdict}
    if verdict == "words" and kind == "words" and given == {"text"}:
        text = asked["text"]
        if isinstance(text, str) and len(text) <= 4000 and (words := normal(text).split()):
            return {
                "verdict": verdict,
                "text": text.strip(),
                "words": len(words),
                "errors": [_errors(words, choice["text"]) for choice in choices],
            }
    if verdict == "best" and kind in ("transcript", "sound"):
        choice = asked.get("choice")
        exact = asked.get("exact", False)
        if (
            type(choice) is int
            and 0 <= choice < len(choices)
            and type(exact) is bool
            and (not exact or kind == "transcript")
            and given <= {"choice", "exact"}
        ):
            return {"verdict": verdict, "choice": choice, "exact": exact}
    if (
        verdict == "ratings"
        and kind == "ratings"
        and given == {"comfort", "clarity"}
        and all(asked[k] is None or (type(asked[k]) is int and 0 <= asked[k] < 3) for k in given)
    ):
        return {"verdict": verdict, "comfort": asked["comfort"], "clarity": asked["clarity"]}
    raise Problem("bad_answer", "Give an answer for this question.")


def reference(vote: Row, choices: list[Row]) -> str:
    """Only a typed reference or a reading explicitly marked exact verifies words."""
    if vote["verdict"] == "words":
        return vote["text"]
    if vote["verdict"] == "best" and vote.get("exact"):
        return choices[vote["choice"]].get("text", "")
    return ""


def strength(value: float | None) -> str:
    if value is None:
        return "Unknown"
    return "Below 10 dB" if value < 10 else "10 to under 20 dB" if value < 20 else "20 dB or more"


def _assess(pairs: dict[tuple[str, str, str], Counter]) -> list[str]:
    """Compare only direct decisions between two alternatives, allowing for multiple pairs."""
    if not pairs:
        return ["No direct comparison yet. A preference does not measure accuracy."]
    lines = []
    for (measure, a, b), tally in sorted(pairs.items()):
        n = tally[a] + tally[b]
        if not n:
            continue
        # Conditional exact two-sided sign test. Ties and choices of a third option say
        # nothing about the ordering of this pair. Include every pair in the correction.
        tail = sum(math.comb(n, k) for k in range(min(tally[a], tally[b]) + 1))
        clear = 40 * len(pairs) * tail < 2**n
        finding = "The lead looks clear" if clear else "Chance could explain the gap"
        lines.append(f"{measure} · {a} {tally[a]}, {b} {tally[b]}. {finding} on these calls.")
    return lines or ["There are no calls that separate the options yet."]


def scores(rounds: list[Row]) -> Row:
    """Keep no decision separate from a loss, and give identical readings equal credit."""
    counts: dict[tuple[str, str, str], Counter] = defaultdict(Counter)
    overall: dict[str, Counter] = defaultdict(Counter)
    pairs: dict[tuple[str, str, str], Counter] = defaultdict(Counter)
    outcomes: Counter = Counter()
    for row in rounds:
        vote, choices = row["answer"], row["choices"]
        outcomes[vote["verdict"]] += 1
        if vote["verdict"] == "skip":
            continue
        slots = {name: i for i, choice in enumerate(choices) for name in choice["models"]}
        pick = vote.get("choice")
        for model, slot in slots.items():
            tally = Counter(offered=1)
            if pick == slot:
                tally["best"] += 1
                tally["exact"] += int(vote["exact"])
            if vote["verdict"] == "words":
                tally.update(words=vote["words"], errors=vote["errors"][slot])
            if vote["verdict"] == "ratings":
                for measure in ("comfort", "clarity"):
                    tally[measure] += int(vote[measure] == slot)
            overall[model].update(tally)
            counts[row["mode"], strength(row["snr_db"]), model].update(tally)
        if vote["verdict"] == "ratings":
            for measure in ("comfort", "clarity"):
                if vote[measure] is None:
                    outcomes[f"{measure}_same"] += 1
        for a, b in combinations(sorted(slots), 2):
            if slots[a] == slots[b]:
                continue
            if vote["verdict"] == "words":
                pair = pairs["Fewer errors", a, b]
                left, right = vote["errors"][slots[a]], vote["errors"][slots[b]]
                if left != right:
                    pair[a if left < right else b] += 1
                continue
            measures = ("comfort", "clarity") if vote["verdict"] == "ratings" else ("choice",)
            for measure in measures:
                pair = pairs[measure.title(), a, b]
                won = vote.get(measure)
                if won in (slots[a], slots[b]):
                    pair[a if won == slots[a] else b] += 1

    def figures(model: str, tally: Counter) -> Row:
        names = ("offered", "best", "exact", "words", "errors", "comfort", "clarity")
        return {"model": model, **{k: tally[k] for k in names}}

    return {
        "models": [figures(model, tally) for model, tally in sorted(overall.items())],
        "groups": [
            dict(figures(model, tally), mode=mode, strength=band)
            for (mode, band, model), tally in sorted(counts.items())
        ],
        "verdicts": outcomes,
        "confidence": _assess(pairs),
    }


def leaderboard(rows: list[tuple[Row, list[Row]]]) -> list[Row]:
    """Pool typed word counts and decisive transcript votes by the version heard."""
    counts: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for vote, choices in rows:
        if vote["verdict"] != "words" and not (vote["verdict"] == "best" and len(choices) > 1):
            continue
        for index, choice in enumerate(choices):
            for model in choice["models"]:
                tally = counts[model, choice["versions"][model]]
                if vote["verdict"] == "words":
                    tally.update(words=vote["words"], errors=vote["errors"][index])
                else:
                    tally.update(decisions=1, wins=int(vote["choice"] == index))
    return [
        {
            "model": model,
            "version": version,
            **{name: tally[name] for name in ("words", "errors", "decisions", "wins")},
        }
        for (model, version), tally in sorted(counts.items())
    ]


def version(data: bytearray, name: str) -> bytes:
    """Make comparable mono WAVs in memory, with no metadata that identifies a version."""
    import numpy as np
    from scipy.signal import butter, sosfilt

    from airsweeper.web.plates import wav

    # Decode one extra second to detect overly long files. Never compare a truncated call.
    try:
        raw = diagnostics.run_program(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-threads",
                "1",
                "-f",
                "mp3",
                "-i",
                "pipe:0",
                "-t",
                "121",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "s16le",
                "pipe:1",
            ],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=12,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise Problem("sound_failed", "The viewer could not convert the sound.", 503) from error
    if not 0 < len(raw) <= 120 * 32000:
        raise Problem("sound_length", "Use sound clips up to two minutes long.", 409)
    samples = np.frombuffer(raw, "<i2").astype(float)
    if name in ("Less rumble", "Voice band"):
        samples = sosfilt(butter(4, 300, "highpass", fs=16000, output="sos"), samples)
    if name in ("Less hiss", "Voice band"):
        samples = sosfilt(butter(4, 3400, "lowpass", fs=16000, output="sos"), samples)
    return wav(samples, 16000)

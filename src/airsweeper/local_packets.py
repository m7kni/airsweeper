"""Offline-only packet rules. No detector registration, field values or packet output."""

import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from airsweeper.detectors import fast_pair
from airsweeper.detectors.burst_formats import IQ, PulseRule
from airsweeper.framing import PacketBody, private_field
from airsweeper.model import Certainty
from airsweeper.packet_rules import FskRule
from airsweeper.packet_spec import FskGate, PacketSpec, PacketTrials, parse_gate, parse_packet_spec


@dataclass(frozen=True, slots=True)
class LocalFsk:
    """One framing hypothesis per run. All lengths include the terminal check."""

    gate: FskGate
    body: PacketBody
    lengths: tuple[int, ...]
    repeats: int = 1
    private_bits: tuple[int, int] | None = None
    facts: tuple[str, ...] = ()

    def supports_rate(self, fs: int) -> bool:
        return self.gate.supports_rate(fs) and fs <= 1024 * self.gate.baud

    def measure(self, iq: IQ, fs: int, trials: PacketTrials) -> tuple[int, dict]:
        groups: Counter[tuple[int, int]] = Counter()
        for _, _, chips in self.gate.payloads(iq, fs, count_symbols=True):
            frame = self.body.unpack(chips)
            if not frame or len(frame) not in self.lengths:
                continue
            if len(chips) - len(frame) * self.body.symbols_per_octet >= 8:
                continue
            if self.body.check != "none":
                suffix = frame[self.body.check_start :]
                trials.count_crc(suffix, 0, self.body.agrees(frame))
            key = 0
            if self.repeats > 1:
                key = (
                    private_field(frame, self.private_bits)
                    if self.private_bits
                    else int.from_bytes(frame)
                )
            groups[len(frame), key] += 1
        # Never condition the CRC probability bound on a selected subset of repeats.
        if self.repeats > 1 or self.body.check == "sum8":
            trials.complete = False
        accepted = Counter[int]()
        for (size, _), count in groups.items():
            if count >= self.repeats:
                accepted[size] += count
        facts = {}
        if accepted and "symbol_rate" in self.facts:
            facts["symbol_rate"] = self.gate.baud
        if accepted and "octets" in self.facts:
            facts["octets"] = sorted(accepted)
        return accepted.total(), facts


def _fsk(table: dict) -> LocalFsk:
    gate = parse_gate(table)
    layout = table.pop("body", {})
    if not isinstance(layout, dict) or ("octets" in layout) == ("length_octet" in layout):
        raise ValueError("body requires exactly one of octets or length_octet")
    body = PacketBody(**layout)
    if body.octets:
        lengths = [body.octets]
    else:
        lengths = table.pop("lengths", None)
        if not isinstance(lengths, list) or not 1 <= len(lengths) <= 255:
            raise ValueError("lengths needs a bounded list of complete body sizes")
    for size in lengths:
        if type(size) is not int or not max(body.minimum, body.extra_octets + 1) <= size <= 255:
            raise ValueError("invalid body size")
        symbols = 8 * len(gate.sync) + body.symbols_per_octet * size
        if not (
            gate.burst_symbols[0] < gate.preamble_symbols[0] + symbols
            and gate.preamble_symbols[1] + symbols < gate.burst_symbols[1]
        ):
            raise ValueError("burst_symbols must contain every allowed frame length")
    repeats = table.pop("repeats", 1)
    if type(repeats) is not int or not 1 <= repeats <= 32:
        raise ValueError("repeats must be in 1..32")
    private = table.pop("private_bits", None)
    if private is not None and not (
        repeats > 1
        and isinstance(private, list)
        and len(private) == 2
        and all(type(v) is int for v in private)
        and 0 <= private[0] < private[1] <= 8 * min(lengths)
    ):
        raise ValueError("private_bits needs an in-frame repeat key")
    facts = table.pop("facts", [])
    if (
        not isinstance(facts, list)
        or len(facts) > 2
        or any(f not in ("symbol_rate", "octets") for f in facts)
    ):
        raise ValueError("unsupported facts")
    if table:
        raise ValueError("unknown packet spec key")
    return LocalFsk(
        gate, body, tuple(lengths), repeats, tuple(private) if private else None, tuple(facts)
    )


type Rule = PacketSpec | LocalFsk | PulseRule | FskRule


def load(path: Path) -> Rule:
    """Read a small local document. Reject extra or malformed tables before opening IQ."""
    with path.open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("packet rule exceeds 16 KiB")
    text = raw.decode("utf-8")
    try:
        table = tomllib.loads(text)
        version = table.pop("version", None)
        if type(version) is not int or version not in (1, 2):
            raise ValueError("expected packet spec version 1 or 2")
        if version == 1:
            return parse_packet_spec(text)
        modulation = table.pop("format", None)
        if modulation == "ppm":
            return PulseRule(**table)
        if modulation == "2-fsk":
            return _fsk(table)
        if modulation == "coherent-header":
            return FskRule(**table)
        raise ValueError("expected format 2-fsk, coherent-header or ppm")
    except (TypeError, RecursionError) as error:
        raise ValueError("invalid packet rule structure") from error


def measure(spec: Rule, iq: IQ, fs: int) -> dict:
    """Return only aggregate measurements for the entire clip, for either CLI route."""
    trials = PacketTrials()
    facts = {}
    if isinstance(spec, LocalFsk):
        bursts, facts = spec.measure(iq, fs, trials)
    elif isinstance(spec, FskRule):
        bursts = sum(fast_pair.repeats(iter((iq,)), fs, spec, local=True))
    elif isinstance(spec, PulseRule):
        bursts = sum(1 for _ in spec.trains(iq, fs))
    else:
        bursts = sum(1 for _ in spec.bursts(iq, fs, trials=trials))
    certainty = Certainty.MEASURED if bursts else Certainty.UNKNOWN
    if trials.confirmed_channels():
        certainty = Certainty.DECODED
    report = {
        "bursts": bursts,
        "trials": trials.total,
        "matches": trials.matches,
        "certainty": certainty.name,
    }
    if facts:
        report["facts"] = facts
    return report

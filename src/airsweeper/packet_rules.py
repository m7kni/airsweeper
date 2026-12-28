"""Over-air packet rules shipped with the detectors."""

import tomllib
from dataclasses import dataclass
from importlib.resources import files


@dataclass(frozen=True)
class FskRule:
    """Symbol rates in baud, fractional clock tolerance and header dimensions."""

    name: str
    rates: tuple[float, ...]
    widths_hz: tuple[int, int]
    tolerance: float
    preamble: int
    octets: int
    repeat_errors: int


def fsk(key: str) -> FskRule:
    """Load a packaged FSK rule by signal type."""
    path = files("airsweeper").joinpath(f"data/packets/{key}.toml")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    rates = tuple(data.pop("rates"))
    low, high = data.pop("widths_hz")
    rule = FskRule(rates=rates, widths_hz=(low, high), **data)
    if not rates or min(rates) <= 0 or not 0 < low < high or not 0 < rule.tolerance < 1:
        raise ValueError(f"invalid clock or passband for {key}")
    return rule

"""Over-air packet rules shipped with the detectors."""

import tomllib
from dataclasses import dataclass
from importlib.resources import files


@dataclass(frozen=True)
class FskRule:
    """Symbol rates in baud, fractional clock tolerance and header dimensions."""

    rates: tuple[float, ...]
    tolerance: float
    preamble: int
    octets: int
    repeat_errors: int

    def __post_init__(self) -> None:
        if not (
            isinstance(self.rates, (list, tuple))
            and 1 <= len(self.rates) <= 2
            and all(type(v) in (int, float) and 20_000 <= v <= 200_000 for v in self.rates)
            and type(self.tolerance) in (int, float)
            and 0 < self.tolerance <= 0.05
            and type(self.preamble) is int
            and 16 <= self.preamble <= 128
            and not self.preamble % 2
            and type(self.octets) is int
            and 4 <= self.octets <= 32
            and type(self.repeat_errors) is int
            and 0 <= self.repeat_errors <= self.octets
        ):
            raise ValueError("invalid header clock, dimensions or repeat bound")
        object.__setattr__(self, "rates", tuple(self.rates))

    def supports_rate(self, fs: int) -> bool:
        return max(200_000, 2 * max(self.rates)) <= fs <= 4_000_000


def fsk(key: str) -> tuple[FskRule, tuple[int, int]]:
    """Load a packaged FSK rule by signal type."""
    path = files("airsweeper").joinpath(f"data/packets/{key}.toml")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    low, high = data.pop("widths_hz")
    if not 0 < low < high:
        raise ValueError(f"invalid passband for {key}")
    return FskRule(**data), (low, high)

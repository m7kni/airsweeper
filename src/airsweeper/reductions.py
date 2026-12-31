"""SDRplay RF step indices and IF reduction in dB, never an overall gain."""

from collections.abc import Mapping
from dataclasses import dataclass

GAIN_ERROR = (
    "SDRplay does not accept a single numeric gain. Remove it and start with "
    "gains = { rfgr = 0, ifgr = 40 } on the radio (RF step and IF reduction in dB). "
    "With IF AGC, omit ifgr."
)
IF_MIN, IF_MAX = 20, 59

# SDRplay API specification 3.15 section 5, pp. 38-39. Upper edge (MHz),
# approximate attenuation (dB) in RFGR index order. Some rows are not monotone.
_LOW = (0, 6, 12, 18, 37, 42, 61)
_HIZ = _LOW[:5]
_VHF = (
    (420, (0, 6, 12, 18, 20, 26, 32, 38, 57, 62)),
    (1000, (0, 7, 13, 19, 20, 27, 33, 39, 45, 64)),
    (2000, (0, 6, 12, 20, 26, 32, 38, 43, 62)),
)
_DX_LOW = (0, 3, 6, 9, 12, 15, 24, 27, 30, 33, 36, 39, 42, 45, 48, 51, 54, 57, 60)
_DX_MID = (0, 3, 6, 9, 12, 15, 18, 24, 27, 30, 33, 36, 39, 42, 45, 48, 51, 54, 57, 60)
_DX_HIGH = (63, 66, 69, 72, 75, 78, 81, 84)
_DX = (
    (12, _DX_LOW),
    (50, _DX_MID),
    (
        60,
        (
            0,
            3,
            6,
            9,
            12,
            20,
            23,
            26,
            29,
            32,
            35,
            38,
            44,
            47,
            50,
            53,
            56,
            59,
            62,
            65,
            68,
            71,
            74,
            77,
            80,
        ),
    ),
    (250, _DX_LOW + _DX_HIGH),
    (420, _DX_MID + _DX_HIGH),
    (1000, (0, 7, 10, 13, 16, 19, 22, 25, 31, 34, 37, 40, 43, 46, 49, 52, 55, 58, 61, 64, 67)),
    (2000, (0, 5, 8, 11, 14, 17, 20, 32, 35, 38, 41, 44, 47, 50, 53, 56, 59, 62, 65)),
)
_HDR = (0, 3, 6, 9, 12, 15, 18, 21, 24, 25, 27, 30, 33, 36, 39, 42, 45, 48, 51, 54, 57, 60)
_BANDS: dict[str, tuple[tuple[int, tuple[int, ...]], ...]] = {
    "RSP1": ((420, (0, 24, 19, 43)), (1000, (0, 7, 19, 26)), (2000, (0, 5, 19, 24))),
    "RSP1A": ((60, _LOW), *_VHF),
    "RSP1B": ((50, _LOW), *_VHF),
    "RSPduo": ((60, _LOW), *_VHF),
    "RSP2": (
        (420, (0, 10, 15, 21, 24, 34, 39, 45, 64)),
        (1000, (0, 7, 10, 17, 22, 41)),
        (2000, (0, 5, 21, 15, 15, 34)),
    ),
    "RSPdx": _DX,
    "RSPdx-R2": _DX,
}


def model_name(key: str) -> str:
    """Return only a recognised device model, not an arbitrary driver string."""
    token = key.lower().replace(" ", "").removeprefix("sdrplay").replace("-", "")
    return next((m for m in _BANDS if m.lower().replace("-", "") == token), "")


def rf_steps(
    model: str, centre_hz: int, *, hiz: bool | None = None, hdr: bool | None = None
) -> dict[int, int]:
    """RFGR to approximate dB, ordered by attenuation. Unknown models get step zero.

    At shared edges or with unknown port/mode use only common indices and the
    smaller attenuation estimate. Never assume a step protects against overload.
    """
    if not 0 < centre_hz <= 2_000_000_000:
        raise ValueError("frequency outside SDRplay reduction tables")
    model = model_name(model)
    if not model:
        return {0: 0}
    rows = []
    low = 0
    for high, row in _BANDS[model]:
        if low <= centre_hz <= high * 1_000_000:
            rows.append(row)
        low = high * 1_000_000
    if model in {"RSPduo", "RSP2"} and centre_hz <= 60_000_000 and hiz is not False:
        rows = [_HIZ] if hiz and centre_hz < 60_000_000 else [*rows, _HIZ]
    if model in {"RSPdx", "RSPdx-R2"} and centre_hz <= 2_000_000 and hdr is not False:
        rows = [_HDR] if hdr and centre_hz < 2_000_000 else [*rows, _HDR]
    values = [min(column) for column in zip(*rows, strict=False)]
    return dict(sorted(enumerate(values), key=lambda pair: pair[1]))


def _integer(value: float, name: str, low: int, high: int) -> int:
    if type(value) not in (int, float) or not low <= value <= high or value != int(value):
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return int(value)


@dataclass(frozen=True, slots=True)
class Reductions:
    """An explicit choice. None for IFGR means IF AGC with a fixed RF step."""

    rfgr: int = 0
    ifgr: int | None = 40

    def __post_init__(self) -> None:
        object.__setattr__(self, "rfgr", _integer(self.rfgr, "rfgr", 0, 27))
        if self.ifgr is not None:
            object.__setattr__(self, "ifgr", _integer(self.ifgr, "ifgr", IF_MIN, IF_MAX))

    def stages(self) -> dict[str, float]:
        """Only stages under manual control, suitable for Radio.gains."""
        return {"rfgr": self.rfgr} if self.ifgr is None else {"rfgr": self.rfgr, "ifgr": self.ifgr}


def configured(gains: Mapping[str, float], *, agc: bool = False) -> Reductions:
    """Resolve absent controls to a starting choice, never complete a partial pair."""
    if not gains:
        return Reductions(0, None if agc else 40)
    if agc:
        if gains.keys() != {"rfgr"}:
            raise ValueError("IF AGC takes rfgr only, not ifgr")
        return Reductions(_integer(gains["rfgr"], "rfgr", 0, 27), None)
    if gains.keys() != {"rfgr", "ifgr"}:
        raise ValueError("set both rfgr and ifgr gain reductions")
    return Reductions(
        _integer(gains["rfgr"], "rfgr", 0, 27), _integer(gains["ifgr"], "ifgr", IF_MIN, IF_MAX)
    )

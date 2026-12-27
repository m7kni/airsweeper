"""Which readings of trunked frames to count on the page and during refresh."""

from typing import LiteralString

from airsweeper.harvest.copies import CARRIER


def one(where: LiteralString) -> LiteralString:
    """Choose the lowest matching tuning across the whole list, even across page boundaries.

    Both readings must meet the same filters and any frozen import marker. The decoder
    can place the sync a few samples apart. OFFSET 0 keeps the probe on the time index.
    """
    return f"""({where}) AND (e.kind<>'frame' OR NOT EXISTS (
    SELECT FROM (SELECT * FROM event e WHERE {where}) o
    WHERE o.recording_id=e.recording_id AND o.protocol_id=e.protocol_id
    AND o.kind='frame' AND o.t BETWEEN e.t-interval '0.5 ms' AND e.t+interval '0.5 ms'
    AND o.freq_hz<e.freq_hz AND o.freq_hz>e.freq_hz-{CARRIER}
    AND o.frame_type IS NOT DISTINCT FROM e.frame_type AND o.encrypted=e.encrypted AND o.checked=e.checked
    AND coalesce(o.fields#>>'{{decoded,slot}}',o.fields->>'slot') IS NOT DISTINCT FROM
        coalesce(e.fields#>>'{{decoded,slot}}',e.fields->>'slot')
    AND (length(e.raw)>0 AND o.raw=e.raw OR e.raw IS NULL AND o.raw IS NULL
         AND o.t=e.t AND o.fields->'decoded'=e.fields->'decoded') OFFSET 0))"""

"""Which readings of trunked frames to count on the page and during refresh."""

from typing import LiteralString

from airsweeper.harvest.copies import CARRIER


# A decoder can place the sync a few samples apart at neighbouring tunings. Use the
# lowest tuning, including on pages that start between two readings. Equal times alone
# are not evidence. OFFSET 0 keeps the probe on the protocol/time index.
def _one(until: LiteralString) -> LiteralString:
    return f"""(e.kind<>'frame' OR NOT EXISTS (
    SELECT FROM event o WHERE {until} o.recording_id=e.recording_id AND o.protocol_id=e.protocol_id
    AND o.kind='frame' AND o.t BETWEEN e.t-interval '0.5 ms' AND e.t+interval '0.5 ms'
    AND o.freq_hz<e.freq_hz AND o.freq_hz>e.freq_hz-{CARRIER}
    AND o.frame_type IS NOT DISTINCT FROM e.frame_type AND o.encrypted=e.encrypted AND o.checked=e.checked
    AND coalesce(o.fields#>>'{{decoded,slot}}',o.fields->>'slot') IS NOT DISTINCT FROM
        coalesce(e.fields#>>'{{decoded,slot}}',e.fields->>'slot')
    AND (length(e.raw)>0 AND o.raw=e.raw OR e.raw IS NULL AND o.raw IS NULL
         AND o.t=e.t AND o.fields->'decoded'=e.fields->'decoded') OFFSET 0))"""


# Arrival counts and the worker see the current load. A frozen page must choose
# its tuning from the same set of imports as the outer event.
ONE = _one("")
FROZEN = _one("o.id<=%(marker)s AND")

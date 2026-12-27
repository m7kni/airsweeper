---
kind: guide
reader: user
---

# Compare receptions

Open a call or message and look under **Receptions**. A transmission is what someone sent. If two recordings caught it, the panel shows two receptions and one transmission. Search still lists both items.

## Check the match

A known link comes from the conversation itself. Otherwise the viewer looks for likely copies in different recordings, even from the same receiver. Overlap alone is not enough. The type and frequency must agree and the starts must be within 0.1 seconds. The viewer compares senders where available, then words or decoded bytes. For calls without either it needs a sender and matching sound lengths. It does not compare waveforms or infer matches from protected content.

Open the other recording from the panel to inspect its details. The panel shows how long the recordings covered this frequency, counting time they share only once. This is time recorded, not time spent transmitting. The viewer leaves out recordings without a known band or length. Frame counts are raw, not estimates of distinct transmissions.

## Choose a copy

- Select **Prefer** beside the better reception. When the copies belong to one conversation, playing that conversation plays the preferred call once.
- Select **Keep separate** if you think these were different transmissions.
- Select **Reset choice** to go back to the automatic match.

The choice applies to this set of items, even after the calls are grouped again. It changes neither the source recordings nor which calls belong to a conversation. If another recording changes the set, check it again. [Export results](export.md) keeps the links between matched receptions.

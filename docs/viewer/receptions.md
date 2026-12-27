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

## Compare two periods

In **Analysis**, set the dates and times in the zone shown above the form. **Evening** sets the start date’s range to 18:00 until midnight. Use the same times with different receivers to compare their coverage. To compare adjacent bands, enter ranges in MHz such as `150..151` and `151..152`. Only the second includes 151 MHz. Choose **Compare**.

Open a bar to see its receptions in [Search](search.md). Each row counts a shared transmission once, even if the preferred copy falls outside the row. If copies straddle an hour boundary, both hours count the transmission but the period total counts it once. When clocks go back, the two hours have separate rows and links.

A zero means the viewer found no matching items during recorded time. **Not recorded** means it found neither coverage nor items. For a band, rates use time recorded in any part of it. For a channel, they use time recorded on that frequency. A gap measures elapsed time between matching calls, not proof that the channel was silent. Open it to inspect the calls on either side.

Choose shorter periods or add search filters if there is too much activity. The viewer asks you to narrow the comparison rather than charting only the first page.

## Find an unusual evening

In **Analysis**, open **Unusual evenings** and choose a date. The viewer compares 18:00 to midnight with the same weekday in the previous four weeks. It ranks the largest rises in transmissions per covered hour. It divides the total earlier transmissions by the total earlier coverage, so a short recording carries less weight. It leaves out frames.

Each channel needs coverage on the chosen evening and at least an hour across two or more earlier evenings. For an identity, every channel it used in the comparison must qualify. Time recorded on several of those channels at once counts once. **New identities in this comparison** means absent from those earlier evenings, not necessarily from the rest of the archive.

Choose a count under a date to open the receptions behind it, including copies. Choose an identity to see its wider history. If imports or copy checks are still running, choose **Compare** again when they finish. An earlier recording that arrives late can change the ranking.

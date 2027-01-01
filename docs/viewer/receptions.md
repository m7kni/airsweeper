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

In **Analysis**, open **Compare periods**. The viewer suggests recent recorded spans in the selected bands and receivers. You can change the dates and times in the zone shown above the form. **Evening** sets the start date’s range to 18:00 until midnight. Use the same times with different receivers to compare their coverage. To compare adjacent bands, enter ranges in MHz such as `150..151` and `151..152`. Only the second includes 151 MHz. Choose **Compare**.

The channel table lines up transmission rates for the busiest channels in either period. Choose a column heading to sort the table, or **Download comparison CSV** to save the totals and channel rows. The delta subtracts Period 1 from Period 2. Percentage change has no value if either period lacks coverage or if Period 1 has a zero rate.

Open a bar to see its receptions in [Search](search.md). Each row counts a shared transmission once, even if the preferred copy falls outside the row. If copies straddle an hour boundary, both hours count the transmission but the period total counts it once. When clocks go back, the two hours have separate rows and links.

A zero means the viewer found no matching items during recorded time. **Not recorded** means it found neither coverage nor items. For a band, rates use time recorded in any part of it. For a channel, they use time recorded on that frequency. A gap measures elapsed time between matching calls, not proof that the channel was silent. Open it to inspect the calls on either side.

An unfiltered comparison counts calls and messages. To compare unknown signals, enter `kind:signal` in **Search both periods**. If a search filter is invalid, correct it in the form and choose **Compare** again. If there is too much matching activity, choose shorter periods or narrow the search. The viewer does not chart a partial count.

## Find an unusual evening

In **Analysis**, open **Unusual evenings** and choose a date and local times. The default is 18:00 to midnight. An end time earlier than the start falls on the next day. The viewer compares the same local times on the same weekday in the previous four weeks. It ranks rises and drops in transmissions per covered hour, excluding frames and unknown signals. It divides the total earlier transmissions by the total earlier coverage, so a short recording carries less weight.

Each channel needs coverage in the chosen window and at least an hour across two or more earlier windows. If the clocks go forward and no time elapses in one of those windows, it counts as no coverage, not as silence. For an identity, every channel it used in the comparison must qualify. Time recorded on several of those channels at once counts once. The viewer shows the saved owner name where available. **New identities in this comparison** means absent from those earlier evenings, not necessarily from the rest of the archive.

Choose a count under a date to open the receptions behind it, including copies. Choose an identity to see its wider history. If imports or copy checks are still running, choose **Compare** again when they finish. An earlier recording that arrives late can change the ranking.

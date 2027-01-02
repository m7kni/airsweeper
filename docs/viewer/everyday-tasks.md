---
description: Play a conversation, trace a radio or group, export reported positions, undo a tag and check a night of recordings in the viewer.
kind: guide
reader: user
---

# Everyday tasks in the viewer

You can search saved data with the live radio off. Playback needs the audio files, but you can still read the results without them. The examples below use invented data and tones, not recordings made on air.

Choose links and buttons with the mouse, or use Tab to reach them and Enter to open them. Use Space to tick a box. Check the time zone at the top before choosing dates.

## Play a conversation from yesterday evening

Open **Calls** and choose **Calls** rather than **Conversations** under **What to list**. Choose **Yesterday evening** to look from 18:00 to midnight. To narrow the list, type a channel name, frequency or mode in **Single channel** and choose a match, or use the range boxes for a frequency not offered. **Slot** and **Colour code** are shown when the filters can include DMR. Search for a word you remember, such as `lantern`, then choose **Play conversation** beside a match.

The player starts with the conversation, not necessarily the matching call. A reply with no stored sound can still appear. Open **Why these calls are together** to compare the grouping limit with the pauses shown between calls. On a wide screen, drag the Details divider or focus **Resize details** and use the arrow keys.

Choose a timed phrase to hear it again. **Edit transcript** keeps your correction beside the automatic reading. Choose **Undo** to remove your change. For review by model, use [Transcript status / confidence](search-coverage.md#review-transcripts).

To compare receivers, choose **Play** beside a reception. **Switch reception** keeps your place in the call. **Prefer** changes which copy the conversation uses. Under **Audio controls**, use **Loop this call**, **Download MP3** or the link to the current moment. Only share the link with someone who should have access to the viewer. Audio filters and volume apply in this browser, not to the stored sound. Long files play without the waveform or silence skipping.

## Filter calls by recorded evidence

In **Calls**, open **Filters**, then **Call evidence**. Enter an exact **CTCSS tone (Hz)** or **DCS code**, keeping any leading zero in the code. **Minimum audio peak (dBFS)** includes the value you enter and leaves out calls without a recorded peak. Choose **Apply call evidence**. To clear a condition, remove its filter chip.

**DMR privacy evidence** appears only when the current filters can include DMR. Choosing a value leaves only DMR calls with that evidence. The label reports what was observed, not whether the call is clear, encrypted or playable. Use **Encrypted** for the encryption filter. Hiding the DMR control does not clear a condition carried by a link. Remove its chip if it no longer fits the scope you want.

Badges show observations the viewer can disclose. No badge does not prove that a tone, code or other evidence was absent. On a conversation card, **Matching call evidence** describes one matching call, not the whole conversation. Open the card to see the other calls separately.

## Narrow and arrange calls

In **Calls**, use **Receiver**, **Tag** and **Favourite only** to filter the list. Open **Access codes** to filter by **RAN** (0 to 1023), **NAC** (0 to 4095) or **Network** (a system name or `MCC:MNC` pair), then choose **Apply access codes**. Remove a condition with its filter chip.

Use **Compact rows** for a denser list, and **Group by** to group loaded conversations by **Talkgroup** or **Channel**. The Calls density, group and **Live follow** choices are remembered in this browser. With **Live follow** ticked, new arrivals refresh the filtered list and keep its filters, sort and open item.

Open a conversation to see its talkgroup, channel or frequency, mode, access codes and speakers above the turns. Choose **Summary**, **Edits** or **Identities** to jump to that section. The timeline shows each call in proportion, with pauses between calls; choose a segment to play from that call. In the player, choose a timed phrase to seek to it, and the waveform shows the played part more strongly than the rest.

## Catch up on calls

Choose **Play all** in **Calls** or **Following**. **Hold** keeps the same group or channel. **Avoid** leaves it out for the time you choose. **Clear scanner choices** removes both restrictions. These choices and the **Played** marks belong to this tab. Hearing a call does not mark it as seen for anyone else.

Open **Queue** to move a call up or down, **Play next**, remove it, sort by time or **Clear played**. With single-key shortcuts on, `n` and `p` move between queued calls and `,` and `.` seek five seconds back or forward. Press `?` outside an input to see the other shortcuts.

To use the same call filters again, choose **Save search**. **Create alert** also uses the filters, not selected rows. From **Conversations**, both act on the individual matching calls, not the whole conversations or their [sort order](conversation-order.md). Use the time controls rather than a date typed into the search box if you want to save the search.

## Name or forget a speaker

In **Calls**, open a call and look for a speaker badge with a time range. Where a private profile is available and you can edit it, open the badge to save a name or delete the profile. Each profile has one editor. On another turn, **Edit voice name** takes you to it. The name is local to the search database. A match is an estimate, not proof of who spoke.

Comparison is on by default. Use **Private voice profiles** in **Calls** to turn it off everywhere, or **Voice settings for this call** for a channel or protocol. The viewer cannot override a setting disabled in the configuration file. Turning comparison off hides the profiles without deleting them.

You can also delete all profiles or just those on a channel. Deletion cannot be undone. The viewer marks affected calls where voice matching is off, so processing them again cannot recreate the deleted profile. Recordings and transcripts stay available.

## Find everything one radio did

In **Search**, enter an identity such as `dmr-radio::EX-101`. Choose **All activity** for the right system. The same number on another system can belong to a different radio. Compare the total with the list and choose **Show them** to include hidden routine frames. See [One radio or device](identities.md) for how the viewer separates identities.

## Follow a group over the past week

In **Search**, enter the group, for example `dmr-group::EX-TG-Week`. Choose **Last 7 days**, then **All activity**. Check that the total is for the chosen time. Read the calls in time order, starting with the oldest if the newest comes first. This looks back through saved activity. It does not start live listening.

## Export reported positions

Search for a sender such as `callsign::EX-120`. If only routine frames matched, choose **Show the routine frames**. Choose **Map** above the results, then **List** to check the reports.

Choose **Open in Search**. Check the filters and match count before you choose **Export**. A station chosen only on the [map](map.md) is not a search filter. Choose CSV for a spreadsheet and confirm **Export**. The [download](export.md) includes the reported positions, not the location of your receiver.

## Undo a tag on several items

With no rows ticked, **Tag** applies to all matches. Check the number and filters in the dialog before you choose **Add tag**.

If you tagged the wrong items, open **Tags and rules**, then **History**. Find the change by its tag and choose **Undo**. When the change offers **Redo**, you can put it back. You do not need to repeat the search, which might match different items by now.

## Check last night's recordings

Open **Home**. Check the date first. If nothing was recorded last night, the viewer can show an earlier night instead. Follow the recording count to see the timeline and list. Open a recording by its start time and check **Errors** and **Stored audio**.

Missing audio does not mean the recording was empty. Choose **See its items** to read what was found, including calls on either side of midnight.

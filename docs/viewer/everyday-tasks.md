---
description: Play a conversation, trace a radio or group, export reported positions, undo a tag and check a night of recordings in the viewer.
kind: guide
reader: user
---

# Everyday tasks in the viewer

You can search saved data with the live radio off. Playback needs the audio files, but you can still read the results without them. The examples below use invented data and tones, not recordings made on air.

Choose links and buttons with the mouse, or use Tab to reach them and Enter to open them. Use Space to tick a box. Check the time zone at the top before choosing dates.

## Play a conversation from yesterday evening

Open **Calls** and choose **Calls** rather than **Conversations**. Choose **Yesterday evening** to look from 18:00 to midnight. Search for a word you remember, such as `lantern`, then choose **Play conversation** beside a match.

The player starts with the conversation, not necessarily the matching call. Look for the line where your time range starts. A reply with no stored sound can still appear in the list.

Choose a timed phrase to hear it again. **Edit transcript** keeps your correction beside the automatic reading. Choose **Undo** to remove your change.

To compare receivers, choose **Play** beside a reception. **Switch reception** keeps your place in the call. **Prefer** changes which copy the conversation uses. Under **Audio controls** you can repeat a call, download its sound or copy the link to a particular moment. Only share it with someone who should have access to the viewer. The filters and volume apply in this browser, not to the stored sound. Long files play without the waveform or silence skipping.

## Catch up on calls

Choose **Play all** in **Calls** or **Following**. **Hold** keeps the same group or channel. **Avoid** leaves it out for the time you choose. **Clear scanner choices** removes both restrictions. These choices and the **Played** marks belong to this tab. Hearing a call does not mark it as seen for anyone else.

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

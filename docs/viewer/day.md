---
description: Open a day in airsweeper, check first sightings and calls against the recording times, then share a link or print the summary.
kind: guide
reader: user
---

# Read a daily summary

On **Home**, choose **Daily summary** for the latest date in the archive. A page covers midnight to midnight in the header time zone, so a clock change can make the day 23 or 25 hours long. Set the time zone before following a count or choosing a date.

Use **Previous day**, **Next day** or the calendar. Underlined dates have entries in the archive. You can also type a date and choose **Go**. Tab reaches the controls and Enter follows a link. Back returns to the same place.

**Copy link** gives you a dated address such as `#/day?date=2025-10-26`. It leaves out the time zone, any words you searched for and any call you opened. Use the same header time zone to see the same interval. Only share it with people who should have access to the viewer. **Print** leaves out the player and navigation.

## Check what was recorded

Start with the recording time. A band with no items can have hours of coverage. A band without recording time gives no evidence about how quiet it was. **What was recorded** shows the longest recorded bands and lets you check bands with no measured cover that day. If even part of an earlier band overlaps a recording that day, it stays out of the missing list.

The times come from the start, duration, centre frequency and sample rate in the archive. Overlapping time counts once. The daily total covers time with any recording. Each channel has its own time in the table. Use **Open recording timeline** to check gaps and unfinished work. A recording alone cannot tell you whether a decoder ran successfully.

## Follow a count

- Choose a count or frequency to [search the day's items](search.md). The counts include separate receptions of the same transmission. Frames appear separately. Use [Compare receptions](receptions.md) to check copies.
- **First seen in the archive** uses the earliest loaded time for each talkgroup, device, protocol or group of clear unknown signals. A gap in earlier coverage may explain a first sighting. For an unknown, the frequency opens the measured group and the time opens its first signal. Manual splits or merges can change the group's current members.
- **Busiest channels** ranks calls, messages and signals together per recorded hour. **Usual** divides the previous 28 days' receptions on that frequency by their combined recording time there. It needs at least one hour across two or more earlier days. For example, eight receptions in two recorded hours give four per hour. Two earlier recorded hours without a reception give zero if they span two days. Missing time contributes nothing. Short recordings can give high rates.
- **Reports and pictures** links to checked position reports, satellite pictures and reports from sensors and other devices. A device can report without giving a readable measurement.

## Listen to a conversation

The page picks conversations by total length and number of known speakers. It counts calls with stored sound that started on this day and leaves out known copies and protected sound. A call with no group stands alone. Choose a time to inspect the call. **Play conversation** uses the normal player, which checks [access to the audio](files.md) and can play calls on either side of midnight.

Enter up to 80 characters in **Words in calls** to find calls whose indexed transcripts contain all those words. The link opens a matching call. Automatic transcripts can be wrong. The lookup runs locally when you ask for it. The summary uses rules and counts and sends nothing to an outside service.

## When a day changes

The [background worker](setup.md#start-the-background-worker) prepares pages from the database. It needs the viewer tables. If a page is waiting, it checks again for a short time. Reload to see later results. A late import or replacement can move a first sighting to another date and change the rates on later days. The dated link always opens the latest available version.

To read the same summary in a client, request `GET /api/v1/day?date=2025-10-26` with `zone` set to the viewer's time zone. Without `zone` the API uses London. Omit `date` for the latest day or add `words` for transcript matches. The response includes the month's `calendar`, inclusive `from` and exclusive `to` times in UTC, and a `built` time. Read `page` when `state` is `ready`. A `pending` day is waiting for the worker. An `absent` day has no recording in the current copy. While `loading` is true the archive can still change.

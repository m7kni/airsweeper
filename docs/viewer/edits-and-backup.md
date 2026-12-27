---
description: Set up the tables for tags, notes, names and corrections in the airsweeper viewer, back them up, restore them, and learn what undo does.
kind: guide
reader: operator
---

# Edits and backup

The viewer keeps tags, favourites, notes, names, corrections, saved searches and automatic rules in its own PostgreSQL schema, `viewer`. You can drop and rebuild the search copy without losing them. They exist nowhere else, so back them up.

Edit an item in its detail panel or tag a result list. Tags and rules has the History, Names, Corrections, Automatic rules, Saved searches and Needs a look tabs. History, the Undo notice and the `u` shortcut use the same history. The addresses for clients are described in `/api/v1/openapi.json`.

## Set it up

1. Create a second database user. It reads the search copy and owns the edits. It cannot change the search copy.

    ```sql
    CREATE ROLE viewer_edit LOGIN PASSWORD '<password>';
    GRANT CREATE ON DATABASE search TO viewer_edit;
    GRANT USAGE ON SCHEMA radio TO viewer_edit;
    GRANT SELECT ON ALL TABLES IN SCHEMA radio TO viewer_edit;
    ```

2. Write its connection string to a private file, such as `edit.dsn`, and name the file in `viewer.toml`.

    ```toml
    [viewer]
    read_dsn_file = "read.dsn"
    edit_dsn_file = "edit.dsn"
    ```

3. Create the tables. This also lets the reading user see them.

    ```sh
    airsweeper viewer migrate --config viewer.toml
    ```

4. Start the viewer again. It now runs one worker process beside the server.

Run `migrate` again after each upgrade. It adds only what is missing.

!!! note "After a rebuild of the search copy"
    Dropping the `radio` schema also drops the rights on it. Grant `USAGE` and `SELECT` again to both users.

## Back up

```sh
airsweeper viewer backup /backups --config viewer.toml
```

This writes one dated file with the whole `viewer` schema and nothing from the search copy. The file gets its name only when it is complete. The command never deletes old files. Nothing runs it for you, so add it to your scheduler.

The file holds your notes and names in plain text. Keep it private.

## Restore

```sh
airsweeper viewer restore /backups/viewer-20250101T030000000000Z.zip --config viewer.toml
```

The database must have no edits yet, otherwise nothing is restored. The search copy may be loaded before or after. A job that was unfinished at the time of the backup comes back as failed. Its history shows what it had done.

## What undo does

Undo works on each item, not on the change as a whole.

- It removes only what that change added. An item that had the tag before keeps it.
- It leaves an item alone if the same value was changed later. The history then says, for example, "8 of 9 undone". Undo the later change first, then try again.
- Redo touches only the items that were undone.
- It leaves an item alone if that item is not in the search copy now. Try again when it is back.

The decoded original is never changed. A correction is stored beside it.

If two windows edit the same note, name or correction, the second save is refused. The reply holds both versions.

## Following

Choose **Follow** on a filtered list in Calls, Search or an identity, or beside a saved search. The viewer keeps the filters, including dates, even if you later remove the saved search. Leave dates open to include future calls. Go to **Home** and open **Following** to check for matches.

Only **Mark all as seen** advances the read position. It covers the whole result, not just the newest items shown. All browsers share it. A recording loaded afterwards but heard before the snapshot appears as imported late. The chart counts matches by day heard, including late imports. New participants are senders not seen in previous matches.

The queue takes the latest hundred unseen calls with sound, including late ones. It uses the preferred reception. Calls without sound still count but never take up queue places. It does not mark anything as seen. Stopping a follow forgets its read position. The backup includes both follows and their read positions.

## Automatic rules

Try an exact or fuzzy search, then choose **Make a rule** with no individual items selected. Name it, choose a tag and preview it. The preview checks all current matches, not just the page you saw. Select a count to inspect its items. Changing a condition clears the preview. Save checks the rule version, conditions and the whole list again, including items on later pages. If they changed, preview again.

A rule records its own tag even if another rule or a hand edit already supplied it. In the item panel each automatic tag shows its rule and version. Removing that copy tells the rule to leave that tag off this item, even after a rule change. Undo the removal in History to allow it again. To turn off a rule, edit it, clear **Apply this rule**, preview and save. Other sources keep their tags.

Saving checks existing items in one transaction. Broad rules can hold up loads and edits, so narrow the search first. The worker checks each loaded recording after building its search rows. Its first pass checks existing recordings too. A run that changes nothing adds no history. Undoing a run affects its changes, not future loads. Undoing the save of a rule also undoes its definition, subject to the same checks for later edits.

If one rule searches for a tag supplied by another, the worker follows the whole chain on each loaded recording. Rule names do not decide the order. A loop of rules cannot start itself or keep itself going after its original match disappears. As in Search, you can require several tags together but cannot exclude a tag with a minus sign.

Preview counts items, not individual tag changes. After a partial undo, one item can have several old tags from the same rule. It appears once in the removal list. History records each tag separately so you can undo the run.

## Large changes

A bulk edit runs as a job. The confirmation shows the filters and the exact size of the frozen list, so items that arrive later are not touched. If the worker stops, the job goes on from its last complete step, at the latest about 30 seconds after a worker is back. Cancelling a job keeps what it has done, and you can undo that part.

A job leaves a note or correction alone if somebody saved another one after the list was fixed. It also cannot change an item that is missing from the search copy when its turn comes. The history lists both as failed, with the reason and the value that is there now. You can try those items again.

## When an item moves

A better decoder can place an item at a slightly different time, which gives it a new key. The worker looks for this after each load, and every edit, undo and redo checks its own items first. It moves the edits only if there is one item of the same type within a quarter of a second, on the same recording and frequency, and at the last check there was nothing similar close by. The history shows the move, and you can undo it.

The worker checks within about a minute of a load. If a similar item appears and the edited one goes away between two checks, the viewer cannot tell this from a move, so the edits follow.

Any other edit goes on the "Needs a look" list and stays as it is until you decide. An item that is not in the search copy cannot be edited in any other way, so an old page cannot change it. An item whose recording is not loaded is left alone.

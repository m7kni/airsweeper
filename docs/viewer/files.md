---
description: Tell the airsweeper viewer where stored audio is on this machine, and read why a call cannot be played.
kind: guide
reader: operator
---

# Give the viewer its files

The database says where each file was stored. The viewer finds the same file on the machine it runs on. No reply, log line or error of the viewer holds a stored path.

## Map the folders

Each entry under `viewer.roots` pairs the start of the paths in the database with a folder on this machine. If you move the viewer, change only `folder`.

```toml
[viewer.roots.audio]
prefix = "/old/results"
folder = "/mnt/results"

[viewer.roots.older_audio]     # optional: a second place that calls were stored in
prefix = "/old/first-store/audio"
folder = "/mnt/first-store/audio"
```

Mount the folders read-only. If both entries match a path, the longer `prefix` is used.

For the results of a [shared harvest](../listen.md), `prefix` must be the folder that holds the plans, or one above it. Each result has a `manifest.json` with the digest of its files, and the viewer must be able to reach it. Audio that does not match its manifest is not played. Files from an older store have no manifest. They are played, and their state says `"checked": false`.

## Play a call

| Address | Answer |
| --- | --- |
| `/api/v1/items/KEY/audio` | The original MP3. Range requests work, so a player can seek |
| `/api/v1/items/KEY/audio?copy=cleaned` | The cleaned copy, if there is one |
| `/api/v1/items/KEY/audio/state` | Whether each of the two can be played, and if not, why |
| `POST /api/v1/items/KEY/audio/cleaned` | Makes the cleaned copy |

Add `recording=UID` if the same key is in more than one recording.

## Why a call does not play

| Code | Meaning | What helps |
| --- | --- | --- |
| `encrypted` | The call is encrypted, or it is not known whether it is | Nothing. Only its details are kept |
| `left_out` | Audio of this type is never played, such as broadcast radio | Nothing |
| `not_stored` | No audio was stored for this call | Nothing |
| `no_audio` | The item is not a call | Nothing |
| `storage_offline` | The folder has not answered for a second | Check the file server, then try again |
| `storage_missing` | The folder is not there or is empty | Check that the share is mounted |
| `storage_busy` | Too many reads are waiting for this folder | Try again |
| `audio_busy` | The replies that are being sent hold 256 MiB of audio together | Close some players, then try again |
| `folder_missing` | The storage works, but the folder of this file has gone | Look for a moved or deleted result |
| `file_missing` | The folder is there, but the file has gone | The same |
| `file_unreadable` | The file is empty, larger than 64 MiB or not readable for the viewer's user | Check its permissions |
| `file_changed` | The file does not match its manifest, or the manifest is missing | Restore the result |
| `file_refused` | The path has a link, a step to a parent folder, or does not end at an MP3 file | Store the file itself in the folder |
| `no_folder` | No `prefix` matches the stored path | Add it under `viewer.roots` |

`/api/v1/health` lists the state of every folder. A folder that hangs does not slow the rest of the viewer, and the viewer uses it again when it answers.

## Cleaned copies

The original is always the default. A cleaned copy has less noise, and can also lose speech, so compare the two. Only analogue calls can have one.

1. Set up the model and its Python as for [`listen enhance`](../listen.md).
2. Make a folder that only the viewer's user can open, outside every folder under `viewer.roots`. Links are followed before the folders are compared, and the viewer does not start if one holds the other.

    ```sh
    mkdir -m 700 copies
    ```

3. Name all three under `[viewer]`.

    ```toml
    copies = "copies"
    cleaner = ["/opt/listening/bin/python", "/opt/listening/dpdfnet2_8khz.onnx"]
    ```

Each copy is made once, when someone asks for it. One call is cleaned at a time and three more can wait. Beyond that the answer is `cleaning_busy`, and you can ask again later. It belongs to the sound and not to its place, so it stays valid if the audio folder moves.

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

## Download a conversation

Open a call in **Calls**. In **Conversation**, choose **Download original** or **Download cleaned** for one MP3 in playback order. The viewer uses the chosen reception of each call and keeps up to a second of each pause. Joining calls needs FFmpeg on the viewer machine.

The viewer checks the whole conversation before sending any sound. An encrypted call rules out the download. Every turn must have the version you chose. Unlike the older page, the viewer never fills a gap in the cleaned version with an original. Make the missing cleaned copies first, or choose the original. The input files together and the resulting file must each fit within 64 MiB.

Use `/api/v1/items/KEY/conversation/audio?copy=original` or `copy=cleaned` with the key of any call in the conversation. Add `&recording=UID` for a key shared by recordings.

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

## Satellite pictures

Choose **Full resolution** to zoom. Drag the picture or use the arrow keys to pan. **Download PNG** saves the selected colour view at its original dimensions. The viewer shows the satellite, catalogue number, elevation and signal-to-noise ratio when available.

The gallery also indexes measured SSTV and WEFAX pictures. They have no checked frame count. Put the amateur reader's digest-named PPM files in the same read-only folder. The viewer serves their pixels as PNGs.

Set `viewer.roots.pictures` to the read-only folder holding the satellite reader's PNG files. The reader stores a bare digest filename in the search copy, so pictures are looked up directly under `folder`. Supply `prefix` as for the other roots, though these references need no prefix removed. Apply the viewer migrations and let the worker catch up. Stopping the worker or unmounting the pictures does not stop the other screens from using the search copy.

The catalogue reads checked LRPT and HRPT frames from the search copy, not from the file mount. A frame names its processing version and an image with its dimensions and count of checked frames. To show a comparison, the search copy must retain both outputs as separate items. The viewer groups runs with the same recording, tuning, source and start sample, or the same timestamp if neither run has a start sample. It does not decode pictures or recover runs that a loader has replaced.

A picture can also describe its numbered instrument `channel` and a `missing_lines` list in the decoded fields. Each entry gives the zero-based image `row` and the absolute `first` sample and `samples` length in the original recording. Only reported, valid sample ranges become recording links. If that list is absent or unusable, the viewer says it has no line map rather than estimating one.

The gallery and item detail never send stored filenames. Before use, the server checks the size, type, dimensions and file digest, then makes a PNG from the visible pixels alone. It can reuse the check and a preview for an unchanged file. Light and Heat are alternate displays of those pixels, not additional sensor channels.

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

## Published examples

For an imported [catalogue or collection](collections.md), mount only the examples cleared for its readers. Configure the prefix recorded by the importer and the read-only folder that holds them.

```toml
[viewer.roots.examples]
prefix = "examples"
folder = "/mnt/examples"
```

Each file needs an entry in the viewer's file list. The browser requests it by identifier. A new name, note or link cannot make a file available. The viewer checks the path beneath the mount and refuses symbolic links. Files share the audio size limit. Keep the originals unchanged and back them up separately. The viewer backup includes the file list and evidence only.

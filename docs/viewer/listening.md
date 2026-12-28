---
kind: guide
reader: user
description: Set up blind listening tests in airsweeper, save a transcript by ear and compare the results with readings from speech models.
---

# Listening tests

Use **Manage** > **Listening tests** to compare transcripts or versions of the same sound. You can also type a reference by ear. The viewer needs [editing](edits-and-backup.md) to start a test or save an answer.

## Choose calls

1. Use **Choose calls in Search** or **Use all calls**. You can also start from Search, an identity or Calls. Set the filters and choose **Listening test** above the results. Tick rows first to use only those rows.
2. Choose a test and how many calls to draw. Pick the speech models or three versions of the sound. Only calls with a finished reading from every chosen model qualify. A model that heard no speech counts as a finished reading.
3. Choose **Start test**. The viewer draws without replacement and stores both the call order and the order of choices on each call. Under **Repeat a draw**, enter a previous seed to repeat that draw on the same eligible calls and choices.

A conversation includes its calls without the extra copies. In a meaning search, **Listening test** takes the newest call for each text on screen and skips texts found only in messages. For a broad search, narrow the time or type if the viewer times out. Calls need stored audio from a supported type. The viewer checks the file when it plays. If the folder is away, return later or skip the call. Encrypted calls are excluded.

## Listen and answer

- **Compare transcripts** shows the words without model names. Choose the closest with a number. Hold Shift with the number for **Exact** if every word is right. You can also choose **None right** or **No speech**. Capitalisation and most punctuation are ignored. Identical readings appear once and share credit.
- **Compare sound** plays three versions. Use A, B and C to listen. Press 1, 2 or 3 to choose, or 0 for **No difference**. **Rate comfort and clarity** asks twice, first for the most comfortable sound, then for the clearest.
- **Type the words** keeps all model readings hidden. Press Ctrl + Enter to save. Mark silence with **No speech**. Leave all models unticked to make references alone.

Press R to replay and S to skip. In the typing box use Alt + R and Alt + S so ordinary letters still work. A skip advances the test and has no vote. **Undo last answer** reopens the previous call, even at the end. Use **Resume** on another browser to continue from the last saved answer. A stale tab cannot change a newer answer.

For sound comparisons, the viewer uses FFmpeg and makes mono copies at 16 kHz with the same peak level, up to two minutes long. **Original** has no extra filter. **Less rumble** cuts below 300 Hz. **Less hiss** cuts above 3400 Hz. **Voice band** applies both. The original file stays as it was.

## Read the results

Results appear at the end or when you choose **Show results**. An early look reveals only answered rounds. It can influence later choices. Expand **By mode and signal strength** to separate radio types and signal to noise ratios. Missing measurements stay unknown.

The comparison counts calls where one option beat the other. A tie, a third choice or a skip gives neither a win. For typed references the win goes to the model with fewer errors on that call. A clear lead needs a two-sided exact sign test below 5% after allowing for all pairs and measures. This assumes independent calls. Repeated speech, looking early and a small or selective sample limit what you can conclude.

The word error rate divides the total words added, lost or replaced by the total reference words. It can exceed 100%. The calculation folds case and ignores most punctuation. Only typed references contribute words. A preferred transcript can still contain errors.

**Export JSON** saves counts and ordered answers with the choices and model names. Keep the file private. It can contain transcripts and your own words. [Edit backups](edits-and-backup.md) keep the tests and their original choices. They do not contain the audio. Saved answers still count if a call's key changes on reload or the recording is removed. If the saved key still points to a call marked as protected or encrypted, that round stays out of the results.

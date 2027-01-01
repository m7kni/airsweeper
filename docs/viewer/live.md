---
description: Listen and record from the viewer with airsweeper live, without disturbing planned recordings.
kind: guide
reader: operator
---

# Use live radio

`airsweeper live` runs on the computer that has the radios. It lends them to the [viewer](setup.md), for listening and for recording on request. A planned recording always comes first.

The browser only talks to the viewer. The viewer passes everything on to this service.

See the [Airspy R2 viewer checks](../radios.md#airspy-r2-viewer-checks) for live audio, retuning and
recording evidence. The [RSPduo hardware checks](../radios.md#hackrf-one-and-rspduo-hardware-checks)
cover live gain and short recordings. Do the [test with a real radio](#test-it-with-a-real-radio)
before you rely on the service.

## Before you start

!!! warning "Update every recording command first"
    A planned recording takes a radio from a live user through a lock that both know. A version of airsweeper without the lock cannot ask for the radio, so a live user can make its recording fail. The same is true for any other program that opens the radio. Name a radio under `[live]` only when everything that records with it has been updated.

- Give each radio its full `serial` in `[[radio]]`. The service refuses a radio that it cannot tell apart from another. For RTL-SDR, use the serial rather than the position in the device list. If no serial matches, check that the right stick is plugged in.
- Every program must see the same lock folder. It is `/run/lock/airsweeper`, or `/tmp/airsweeper` where `/run/lock` does not exist. Set `AIRSWEEPER_LOCKS` for all of them to use another.
- In a container, mount that folder from the host: `--volume /run/lock/airsweeper:/run/lock/airsweeper`. Create it first with mode 1777.
- Run `airsweeper live` as one user. Only that user can write its lock files, and live use of the radio is refused to any other. Planned recordings may run as any user. One that runs as another user than the service, root apart, can ask for the radio but cannot stop a live process that hangs.

## Start it

1. Add the radios to `config.toml` in the data folder of the radio computer.

    ```toml
    [live]
    listen = "192.0.2.10"      # an address that the viewer can reach
    labels = ["roof"]          # radios that may be used live
    warning_s = 60             # notice before an announced recording
    ```

2. Start the service. Use the data folder in which `airsweeper analyse` or `airsweeper run` works, so that recordings are processed.

    ```sh
    airsweeper live --data /srv/airsweeper
    ```

3. Set `live = "http://192.0.2.10:8091"` under `[viewer]` and restart the viewer.

!!! warning "There is no login"
    The service refuses browsers, but any program that can reach the port can use the radios. Let only the viewer reach it.

## Local streaming

Run the browser, viewer and live service where they share the same loopback interface. Set
`listen = "127.0.0.1"` in both `[viewer]` and `[live]`. Set `live = "http://127.0.0.1:8091"` and
`live_streams = true` under `[viewer]`. Restart both services and open the viewer at
`http://127.0.0.1:8090` or at your configured viewer port. Local streaming is off by default.

The container image sets `AIRSWEEPER_LISTEN=0.0.0.0`, which overrides `listen` in both sections. With
`live_streams = true`, the viewer refuses that listener. Set `AIRSWEEPER_LISTEN=127.0.0.1` for both
container processes. This binds them to loopback **inside** the container. Ordinary port publishing,
even to host loopback, cannot reach a container's loopback listener. Use a browser in the same network
namespace as both services, or run the viewer and live service directly on the browser's machine with
loopback listeners.
If neither is possible, leave local streaming off. Do not expose or forward the live service port.

Local streams require the viewer's own origin and the same live grant and request allowance as HTTP.
The browser cannot send commands over a stream.

**Tune live** in a Search or Calls item, Sweep history or the Signal workbench fills the frequency box. Press **Tune** to apply it. Opening a shared address never changes a radio by itself.

The waterfall shows peak power as a solid blue line and mean power, when available, as a dashed green line. The shaded edges fall outside the usable band. Hover for frequency and power, click to tune, or drag an amber edge to set the passband. Use **Spectrum cursor** to read frequency and power with the keyboard. Zoom and pan change only the display.

The UK plan supplies band names and boundaries. Pink marks show up to 100 decoded or measured signals from the latest saved sweep. Open **Latest sweep marks** for their frequencies and types as text. They do not identify what is on air now. The plot and its keyboard controls were checked with invented data.

After tuning, set **VFO 2 MHz** to a second channel in the usable band and press **Tune VFO 2**. Both receivers share one wideband input. Remove the second before moving the radio outside that band or changing gain. Use the squelch sliders and press the corresponding **Tune** button to silence channels below the chosen level. The meters show power relative to full scale, not calibrated antenna power. A near-overload warning means a sample came within one per cent of the converter limit. CW produces a 700 Hz tone.

Choose **WFM** to listen to broadcast FM on either receiver. The local player uses stereo when the station's stereo pilot is strong. It blends to mono as the pilot weakens and plays in mono if there is no pilot.

Choose **Show tuned radios together** to see the other active radios beside the selected one. Their recording buttons use up to 60 seconds. Select a radio to choose another duration.

## Listen and record in the viewer

With no service set up, **Live radio** links to saved items instead. The rest of the viewer works without a radio.

Choose a radio, enter the frequency in MHz, choose the mode and press **Tune**. **Listen** pauses the saved player. Selecting another radio changes the controls, not what you hear. With local streaming, live sound stays in the player when you leave the screen. Playing a saved call lowers live sound until the call pauses or ends. Use **Mute**, **Solo** or **Pan** to mix receivers. Without local streaming, leaving the screen stops live sound. Neither stops a recording.

After tuning, choose **RF gain** from the steps the radio offers and press **Tune** again to apply it. While recording, you can change the frequency and mode if the whole channel fits inside the band shown. You cannot change the gain or release the radio until recording ends.

For SDRplay, including SoapyRemote, use **RF attenuation** and **IF attenuation** instead. More attenuation means a weaker signal. Before the first tune you can use the configured step or step 0. After tuning, RF steps show approximate dB at the current radio centre, in order of attenuation. The choices depend on the model, antenna and frequency. An unknown model allows only step 0. If the step is unavailable when you retune, choose step 0 and try again. Set IF attenuation in whole dB from 20 to 59. With automatic IF gain the radio controls that stage, so you see only the RF control. Press **Tune** and check the applied values before recording.

Set the duration in seconds and press **Record** on the tuned radio. To record on another radio at the same time, select it and repeat these steps. Use the strip above any screen to stop a particular recording, even if the selected radio is busy. If the link fails, wait for the service to confirm the outcome. **Processing** shows the state of each part and links to its items as they arrive in the search copy.

## What a planned recording does

| Situation | What happens |
| --- | --- |
| The recording was announced with `--at` | A live user is warned `warning_s` seconds before, 60 by default. The radio is given up 2 seconds before the start |
| Another planned recording already holds the radio | The second plan is refused. Choose a later start or another radio |
| The recording starts without notice | The live user loses the radio at once and sees why. There is no warning, because waiting would delay the plan |
| The live process does not let go | The recording waits 5 seconds, stops that process with every program that it started, and starts |
| It cannot be shown which process has the radio, or it may not be stopped | The recording stops nothing it is not sure of, says which process it may be, and starts anyway. It fails if the radio is still busy |
| The lock folder cannot be used | The recording starts anyway and says so. Live use is refused |

To announce a recording, start the command early and say when it must begin:

```sh
airsweeper record --radio roof --at 2026-01-01T02:00:00Z
```

`airsweeper run` takes `--at` as well. It holds each radio from the start time until its recorder exits. Announcing a future recording does not reserve the radio against other plans before that time.

`plan` and `doctor` ask the live service what a radio can do, and leave its user alone.

A recording on request that a plan interrupts is kept as partial.

## Recordings on request

- A recording keeps one identifier from start to end. Longer ones are saved in parts of 60 seconds that all carry it as their pass.
- It goes into the normal queue of the data folder under the label of the radio with `-live` behind it. So it never counts towards the backlog that makes a planned recording pause.
- It needs room for itself, for the reserve and for four minutes of planned samples from every radio in `config.toml`, each at the rate that a plan uses. An Airspy R2 at 10 MS/s needs 9.6 GB for that. A recording stops early when that room is lost.
- Closing the browser does not stop it. When nobody listens and nothing records for `idle_s` seconds, the radio is given back.

| State | Meaning |
| --- | --- |
| `running` | Samples are being recorded |
| `saving` | The samples are being put away. This is tried again until it works |
| `complete` | The whole length that was asked for |
| `partial` | Shorter. `reason` says why: stopped on request, a plan, a lost radio, a full disk or a restart |
| `failed` | No samples |

In **Processing**, **Dropped samples: not counted** means the API reports `dropped: null`.
This is not zero. A zero means the capture path supplied a count of zero.
The Airspy live stream stops when the driver reports a loss, but does not pass a loss count to the recording.
A `complete` recording has the requested number of saved samples. It does not prove that there were no gaps.

While the service waits for the catalogue, `recorded_s` shows the length of the samples it captured, not the time spent waiting. The optional `save_note` explains the automatic retry. You do not need to start another recording.

After a restart, the service puts away what it finds and reports it in one of the last three states.

### Publish saved items automatically

To connect `airsweeper live` to an existing shared harvest search database, install the search extra and set `AIRSWEEPER_LIVE_DSN_FILE` for the live service. Give it the path to a private file containing the loader connection string. The viewer's read and edit accounts cannot do this work. The file must belong to the live service user and be readable only by that user. Do not add the same recordings to a harvest plan.

For recordings requested while connected, **Processing** follows publication instead of survey analysis. After recording, the service measures the requested channel in each part, including a partial last part. It publishes signal evidence, not audio or message content. Follow the link for a saved part to search its items. A quiet recording can have no items. The survey queue and original recordings stay in place.

If publication fails, the service reports a pending import and tries again, including after a restart with the same setting. Without this setting, new recordings go only to the survey queue. Connecting later does not publish them.

## Addresses of the viewer

The others start with `/api/v1/live` as well. A change is a `POST` with JSON.

| Address | What it does |
| --- | --- |
| `GET /api/v1/live` | State of each radio and the newest recordings. `available` is false when the service is off |
| `WebSocket /radios/{radio}/waterfall` | Binary peak and mean rows. Local streaming only |
| `GET /marks?low=99000000&high=101000000` | UK bands and the latest sweep marks in a range of up to 10 MHz |
| `GET /radios/{radio}/events` | Server-sent events: `status`, `spectrum`, `warning`, `released` and `lost` |
| `WebSocket /radios/{radio}/audio` | PCM frames tagged by receiver. Mono by default. Add `?stereo=1` for WFM stereo. Local streaming only |
| `GET /radios/{radio}/sound` | Mono WAV stream. Reopen it after a retune that changes the sample rate |
| `POST /radios/{radio}/tune` | `hz`, `mode` (`am`, `nfm`, `usb` or `lsb`) and optionally `gain` and `width_hz`. For SDRplay, omit `gain` or use `"auto"`. Numeric gain is refused. Send `rfgr` and `ifgr` together (start with 0 and 40), or just `rfgr` with automatic IF gain. Omit both to keep the applied values or start with the radio settings. The reply includes `rf_steps`, `rfgr` and `ifgr` (null for automatic IF gain). Specify `slot` 0 or 1 for VFO operation, including `cw`, `wfm` and optional `squelch_dbfs`. Send only `slot` 1 and `remove` true to remove the second receiver |
| `POST /radios/{radio}/record` | `seconds`, up to `longest_s` |
| `POST /radios/{radio}/release` | Gives the radio back |
| `GET /recordings/{id}` | How it ended, and how far its processing is |
| `GET /recordings/{id}/saved` | Public keys of the parts in the viewer's search copy |
| `POST /recordings/{id}/stop` | Stops this recording only, and says which it was |

On the audio socket, the high bit of the receiver byte marks frames with interleaved left and right samples. The low bit still identifies the receiver.

The spectrum covers 200 ms of samples per row by default. Tuning a VFO with `slot` switches to 16 rows per second. The blue trace and waterfall show peak power.
The green trace shows mean power, averaged before conversion to dBFS. Change the palette,
floor or ceiling to redraw new rows without changing the gain. The newest row is at the top.
Recording takes priority if the radio falls behind. A slow viewer sees only the latest row.

Each `spectrum` event keeps the peak array `db` and adds `mean` in the same frequency order.
Older services send only `db`.

While a radio records, another channel can be chosen inside what it receives already. Anything else would spoil the recording and is refused with the reason.

## Programs that open a radio

All of them go through `open_source()` in `src/airsweeper/sources/`, which takes the lock.

| Program | When it opens a radio |
| --- | --- |
| `airsweeper record` | For the whole recording |
| `airsweeper run` | Briefly at the start, then one `record` for each radio |
| `airsweeper plan`, `airsweeper doctor` | Briefly, to read what it can do |
| `airsweeper live` | While somebody listens or records |

The live service holds a radio in a process below a guard. The guard stops every program below it, whatever ended that process, and lets go of the lock last. Some drivers can only be stopped this way:

| Driver | Where the radio is held | When it hangs |
| --- | --- | --- |
| `rtlsdr` | In a separate receiver process | That process is stopped |
| `airspy`, `soapy` | In a library inside the process | The process is killed, as there is no other way |

On Linux nothing is left behind, even when the service or the guard is killed. When both are killed at once, a driver's program can stay until the next planned recording stops it. On macOS a program that left the process group can stay, and nothing finds it. A planned recording in another container cannot see these processes. It then relies on the live service to let go.

A planned recording never stops a process because of what a lock file says. The kernel must show that the process shares the lock, that it could write the file, and that the file belongs to the same user. That needs `/proc`, so on macOS a planned recording stops nothing.

`listen`, `harvest`, `analyse` and the detectors read files. `demo` uses an invented radio. Looking for connected radios lists them without receiving.

## Test it with a real radio

Do this when no recording is planned. It takes about 15 minutes and needs one radio.

1. Check that nothing uses the radio: `airsweeper doctor --data /srv/airsweeper` must show its range, not a problem.
2. Start the service and tune to a station that you may listen to. Check that the spectrum moves, that the sound is right and that the frequency is right.
3. Record 30 seconds. Check that it ends as `complete`, saves 30 seconds of samples and reaches `done` in **Processing**.
   Expect **Dropped samples: not counted** for Airspy live. Do not treat that as a zero count.
4. Start a recording of 300 seconds. In another terminal, announce a short plan for three minutes from now, with a separate data folder and a short pass:

    ```sh
    airsweeper record --data /srv/airsweeper-test --radio roof --at "$(date -u -d '+3 minutes' +%Y-%m-%dT%H:%M:%SZ)"
    ```

5. Check that the warning comes a minute before, that the radio is given up, that the first planned recording starts within a few seconds of its time, and that the live recording is `partial`.
6. Tune again and start the same plan without `--at`. Check that it takes the radio within a few seconds.
7. Tune again, start a recording and unplug the radio. Check that the recording becomes `partial` within about 15 seconds. Plug the radio in and tune again.
8. Start a recording and end the service with `kill -9`. Start it again. Check that the recording is `partial`.
9. Delete the test data folder.

If a step fails, remove the radio from `labels` and restart the service. Planned recordings then work as before.

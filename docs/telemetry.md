---
description: Send optional traces, metrics and logs to an OpenTelemetry receiver.
kind: guide
reader: operator
---

# Watch a command with OpenTelemetry

OpenTelemetry is off by default. Install `airsweeper[otel]` in your Python environment and set an OTLP HTTP endpoint to enable it. In a source checkout, use `uv run --locked --extra otel` before the command. Leaving the endpoint unset keeps the SDK out of the command. Set `OTEL_SDK_DISABLED=true` to turn off all three signals even if an endpoint is set. The separate [RF health metrics](#monitor-rf-health) use local text files.

## Try it on this computer

Save this as `collector.yaml`. It accepts OTLP over HTTP and prints counts. It has no exporter to another service.

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  debug:
    verbosity: basic
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [debug]
    metrics:
      receivers: [otlp]
      exporters: [debug]
    logs:
      receivers: [otlp]
      exporters: [debug]
```

Publish the port on the loopback address. In one terminal run

```sh
docker run --rm -p 127.0.0.1:4318:4318 \
  -v "$PWD/collector.yaml:/etc/otelcol/config.yaml:ro" \
  otel/opentelemetry-collector:0.167.0 --config=/etc/otelcol/config.yaml
```

In a second terminal run

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 airsweeper detectors
```

The collector should print counts for traces, logs and metrics. Stop it with Ctrl+C. For one signal alone, leave the general endpoint unset and set the full URL, for example `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:4318/v1/traces`.

## Set export timeouts

The OTLP HTTP exporter defaults to 0.25 seconds. Set `OTEL_EXPORTER_OTLP_TIMEOUT` in seconds if your receiver needs more time. `OTEL_EXPORTER_OTLP_TRACES_TIMEOUT`, `OTEL_EXPORTER_OTLP_LOGS_TIMEOUT` and `OTEL_EXPORTER_OTLP_METRICS_TIMEOUT` override it for their own signal. A timeout that is not a positive, finite number uses the short default.

Harvest snapshot exports, including the queue observer and relay, use a 2 second timeout instead of these settings.

For the general telemetry exporter, the export timeout does not extend command shutdown. After the command finishes, it waits at most 850 ms for telemetry, or 2.5 seconds if the exporters are still starting. If the wait runs out, it prints `Telemetry shutdown timed out. Some events may be missing.` to standard error. This does not change the command's result or exit status.

## Find a slow recording

For continuous analysis or capture under `run`, search for a `recording` root by duration. Each recording gets its own sampling decision and links to the process span. You can inspect a completed recording before the process stops. Follow its worker spans to see preparation and examination.

For a bounded command such as a single analysis batch, start with the `command` span and look for its `recording` children. An airsweeper command started by the telemetry wrapper shares the wrapper's trace. A stage span summarises the work at the end of the job. Read `radio.duration` for total seconds spent in the stage.

- Compare `radio.job.files.done`, `radio.job.seconds.done` and `radio.job.speed`. A speed of 2 means two seconds of recording processed per second of elapsed time in that process.
- Group `radio.job.stage.duration` by `radio.phase` and `radio.decoder`. Timings can overlap. `capture` covers recording new samples, while `process` tracks work on a saved recording.
- `radio.job.checks` counts passed and failed checks by decoder. A detector that finds nothing can give no checksum verdict.
- Look for `radio.job.errors` and follow the trace to the failure log. The report keeps the exception class and stack locations. It withholds message text, arguments and child output.

If you use the telemetry wrapper with `--phase record`, replace it with `--phase process` for work on a saved recording or `--phase capture` for recording new samples. The wrapper rejects `record` before running the command. To follow new captures in a dashboard or alert, filter `radio.phase` on `capture` rather than `process`.

Keep the collector private. Recording file names can contain a frequency, a time or a radio label. They may appear in spans and logs. Use plain names for imported recordings. File names and frequencies never become metric labels. Leave endpoint credentials out of command arguments, file names and service settings. The [privacy rules](law-and-privacy.md) also apply to exported diagnostics.

## Follow a recorder

With OTLP metrics enabled, set `AIRSWEEPER_RECORDER_NAME=ochre` in the environment of one `airsweeper record` process. Choose a different public alias for each radio. Start with a lower-case letter and use at most 24 lower-case letters, digits, underscores or hyphens. Never use a serial number, location or host name. A missing or invalid alias switches these readings off. The recorder never substitutes the radio label from the configuration.

The `radio.recorder` label carries that alias. Under the `radio.recorder.` prefix, `state` is 0 when finished, 1 while recording, 2 while paused, 3 while waiting to retry and 4 on interruption or failure. `frequency` is the centre in Hz and `sample_rate` is samples per second. These are values, not labels. Enable the readings only if you may share the tuning information.

`saved` (seconds), `bytes` (before compression) and `lost` (missing samples) accumulate for this process when a recording enters the catalogue. Loss includes shortfalls and drops the driver reports, not discarded attempts. A driver that cannot detect drops can understate loss. These readings cover every driver through the same recorder. They were checked with an invented source, not a radio.

### Check continuous recording

`python -m airsweeper.continuous` reports one set of readings across all its radios. It ignores `AIRSWEEPER_RECORDER_NAME`. It sends no radio label, tuning or recording name with these readings.

Try two passes with an invented radio and a fresh local destination:

```sh
work=$(mktemp -d)
mkdir "$work/out"
printf '%s\n' '[storage]' 'reserve_gb = 0.0' '[[radio]]' 'label = "example"' 'driver = "synthetic"' 'rate_hz = 8000' 'gain = 0' > "$work/config.toml"
python -m airsweeper.continuous --data "$work" --destination "$work/out" \
  --watch 100000000 0.5 --watch 110000000 1 --passes 2
```

Expect four compressed pairs. To load them into a search copy, [point incremental ingest at the destination](ingest.md#connect-a-continuous-recorder). Each watch gives the centre in Hz and the duration in seconds. Omit `--passes` to repeat until stopped. Set a free space reserve before recording for long periods. The storage limits apply separately to local recordings and the destination. Use a dedicated local data folder and an existing destination that supports hard links and directory sync.

The radios can start the next watch while one worker compresses and delivers finished recordings. Allow local space for all radios, the waiting recordings and a compression draft. When space runs short, the recorder pauses to let delivery catch up. If there is still too little room, a fixed number of passes ends with an error. A repeating run waits and retries.

On SIGINT or SIGTERM the recorder stops taking new samples and waits for delivery of completed recordings. A slow destination can delay exit. The worker verifies the samples before publishing the description. It removes its own local pair only after verifying the destination. If the destination is unavailable, completed pairs stay on local disk. Run the same command with `--passes 0` to retry delivery without recording. Keep the `continuous` folder and its receipts together. If a receipt is missing or the recording changed, the recorder stops rather than taking ownership. Preserve the files for inspection.

For receivers that deliver samples by callback, the recorder can queue a second of raw samples plus one block, up to 64 MiB or 4,096 blocks per radio. At 10 million samples per second with 16-bit I and Q, a one-second pause in writing uses about 40 MB. A longer pause can still lose a watch. The live display keeps its shorter queue.

If a receiver reports a gap or stops supplying samples during a watch, the recorder discards that watch. It delivers complete recordings from the other radios and advances to the next watch. A repeating run waits one second after a round with a rejection. A fixed run finishes its scheduled watches and exits with status 1 if it rejected any. If `rejected_watches` keeps rising, check the receiver and its connection. Errors opening or configuring a radio still stop the run.

Watch `radio.job.files.waiting` for undelivered recordings and `radio.job.disk.free` for free local bytes. `radio.job.clipped.values` counts individual I and Q values at or above 0.985 of full scale in magnitude. `radio.job.watches.rejected` counts failed watches since startup. If a gap has no measured length, the recorder prints `lost_samples=unknown` for that watch and increments `radio.job.loss.unknown`. It stops reporting `radio.job.lost.samples` until restart because the total is no longer known. Point `--temperature-file` at a sensor that returns millidegrees Celsius to report the last successful reading as `radio.job.temperature` in degrees Celsius. These readings were checked with invented samples and a simulated sensor, not hardware.

## Relay harvest snapshots

With an OTLP metrics endpoint or a snapshot directory, `cluster run` reports every 15 seconds and when it completes, drains or stops if the queue changed. The [publisher](https://github.com/m7kni/airsweeper/blob/main/src/airsweeper/job_snapshots.py) sends the public node alias from the settings and replaces the plan key with a stable digest label. Use only public aliases, following the recorder alias rules. The publisher samples the logical processor count, one minute load and physical memory where available. It does not collect host names. `OTEL_SDK_DISABLED=true` also disables the directory.

On a node without a collector, give the publisher an existing private directory via `AIRSWEEPER_HARVEST_METRICS_DIR`. This takes precedence over direct snapshot export. Leave all OTLP settings and credentials off that node. The publisher writes one small file per observation. Give the relay access to the files and permission to remove them. Use a dedicated directory, trusted writers and a quota. The publisher drops readings rather than blocking work when storage stalls or fills.

On one trusted machine with the `otel` extra and the metrics endpoint configured, run this periodically. Replace the example directory and list every approved alias. Do not overlap runs.

```sh
python -m airsweeper.job_snapshots ./gauges --node gold --node green
```

The relay keeps the observation time and node. Keep clocks in sync and relay often enough for the receiver to accept old samples. It removes files after a successful export. If export or removal fails, the relay leaves that file and later snapshots from the same node for the next run. This applies across plans because they share machine readings. Other approved nodes continue. A non-zero exit means some files may need attention. Check access, approved aliases and delivery before retrying. A crash after delivery but before removal can repeat a gauge at the same timestamp. These are absolute readings, not increments. The relay was checked with invented snapshots and a local receiver.

## Observe a running queue

If the workers started without telemetry, set an OTLP metrics endpoint on one trusted machine. Install the `search` and `otel` extras. Use a [node settings file](shared-harvest.md) with a private connection file. Check that every node alias in this database is safe to share. Run this command periodically, for example once a minute:

```sh
airsweeper cluster node.json report
```

This reads all seeded plans in the database once. It does not open the plan file, start workers, claim work or change the queue. The database role needs `USAGE` on schema `radio` and `SELECT` on `radio.harvest_plan`, `radio.harvest_control` and `radio.harvest_job`, plus `radio.harvest_pass` when the queue supports pass tracking. It sends directly, not through the spool. It reports nodes with controls or assigned work and uses the observer alias for an unassigned plan. It cannot measure remote machines. A delivery failure gives a non-zero exit. Check the endpoint before retrying.

Under `radio.harvest.`, `files.done`, `files.open`, `files.waiting` and `seconds.waiting` describe the whole plan. Files waiting include open and failed recordings. `seconds.waiting` is remaining cost, not elapsed time; it credits completed passes and retains a share for the final join. `node.open` counts local recording and helper jobs and `node.done` counts completed recordings. `paused` covers a plan-wide pause or stop, not a pause on one machine.

For open recordings with a published pass list, `passes.done` includes the first pass. `passes.left` includes `passes.open`. Older queues without pass tracking still report files. `progress` is the last known pass advance or recording acceptance in Unix seconds. `finish` projects the remaining passes from each recording's last advance at its own measured pace. The slowest projection wins. Zero means unknown, including when the plan is paused or stopped or any unfinished recording lacks two timed pass completions. The estimate excludes the final join and can fall behind if work stalls. These reports were checked with invented queues and a local receiver, not recordings.

## Follow live radio

Enable OTLP in both the viewer and `airsweeper live` to follow a control request across the two processes. Only control requests carry `traceparent`. The service reads it after its usual viewer header check. Live signals use route templates and `radio.slot`, the position in the configured radio list starting at one. They omit radio labels, serials, frequencies, plan names, recording names and file paths.

- Compare `radio.live.open.duration` with `radio.live.session.duration` in seconds. Group session length by `radio.reason` to distinguish release, idle timeout, shutdown, a plan taking over and a lost radio. `radio.live.refusals` counts refused requests by reason.
- `radio.live.samples.lost` counts drops the driver reports on completed sample runs. An interrupted run or a driver that cannot count drops gives no reading, not a measured zero.
- `radio.live.captures` counts live recording requests by outcome: `made`, `partial`, `failed` or `refused`. `radio.live.save.failures` counts attempts, so one capture may cause several failures. Check `radio.live.captures.waiting` and `radio.live.oldest.age` in seconds for captures still awaiting storage. The age uses the recorded end time if available, otherwise the request time. These gauges cover the service, not a separate scheduled recorder.
- For sound and events, `radio.live.stream.first_byte.duration` measures seconds to the first body bytes while the stream is open. The viewer also marks the first bytes received on its request span. The service does not hold a span for the stream.

## Check a scheduled listening copy pass

For `listen enhance`, filter on `radio.role=enhance`. At the end of the pass, `radio.job.files.done` counts new copies and `radio.job.files.errors` counts failed attempts. `radio.job.files.waiting` includes failed files and any files the program did not reach. An empty pass reports three zeros and starts no child. A non-empty pass times one batch in `radio.job.child.duration`. File names and program output stay out of all three signals.

Some commands start telemetry themselves rather than using the common command wrapper. These include `cluster run` and the `listen` commands `conversations`, `enhance`, `import`, `transcribe`, `sync` and `embed`. Do not expect a command trace from `listen modes`, `listen query`, `listening export`, `integrations sondehub`, `cluster-plan`, `cluster-check` or the viewer import and clip commands.

## Tell local losses from delivery failures

`radio.job.lost`, shown as **Telemetry lost locally** on the job dashboard, counts events lost in the airsweeper dispatcher. It does not count drops in the OpenTelemetry batch queues or failures at the receiver.

To see those separately, configure a metrics endpoint and set `OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED=true`. The OpenTelemetry SDK in each opted-in process sends these measurements.

| Metric | Unit | How to read failures |
| --- | --- | --- |
| `otel.sdk.exporter.operation.duration` | seconds | Count histogram observations with `error.type` or `http.response.status_code`. Group by `otel.component.type` to separate traces, logs and metrics. The count is failed batches, not items or individual retries. |
| `otel.sdk.processor.span.processed` | spans | Count only points with `error.type` to see spans the trace batch processor dropped, for example when its queue was full. |
| `otel.sdk.processor.log.processed` | log records | Count only points with `error.type` to see log records the log batch processor dropped. Metrics have no batch processor queue. |

In **Health and telemetry**, compare **Telemetry lost locally** with **Telemetry delivery failures (all programs)**. The second panel shows cumulative counts for each service instance in the `airsweeper` namespace. The Program selector does not apply because SDK metrics lack `radio.program` and `radio.role`. Compare failed batches by exporter. Do not add them to the counts of individual dropped spans and log records.

The SDK metrics exclude the receiver address and exemplars. They can only report a failure if a later metrics export gets through. A shutdown deadline can cut that export short too. If metrics are missing, check standard error and check receipt at the collector. The shutdown timeout warning is not a metric.

## Resource attributes

Traces, metrics and logs from a process share one OpenTelemetry resource. Set `OTEL_RESOURCE_ATTRIBUTES` to a comma-separated list of `key=value` pairs, for example `deployment.environment.name=test`. Percent-encode commas in values. Only include values you want the receiver to see. airsweeper does not detect a host name when it builds the resource. If you set `host.name` yourself, the receiver gets that value.

| Attribute | Value |
| --- | --- |
| `service.name`, `service.namespace` | The name set by the command or wrapper, and the `airsweeper` namespace. These take precedence over environment settings. |
| `service.version` | The installed airsweeper package version, not an operator setting. |
| `service.instance.id` | A random UUID per process, unless you set an alias of 1 to 48 ASCII letters, digits or hyphens. The role is appended to a valid alias. An invalid alias is ignored. |
| `telemetry.sdk.language`, `telemetry.sdk.name`, `telemetry.sdk.version` | SDK defaults: `python`, `opentelemetry` and the SDK version. |
| `radio.source.build` | A short digest of the source file that initialised telemetry, not a version of the whole checkout. |
| `radio.node` | A validated shared harvest node, when configured. This takes precedence over any `radio.node` in `OTEL_RESOURCE_ATTRIBUTES` and also becomes a metric label. An attribute set only in `OTEL_RESOURCE_ATTRIBUTES` stays on the resource. |

## Metrics and events

Metric names below are OpenTelemetry names. A Prometheus receiver can add unit and counter suffixes. Job metrics have `radio.program` and `radio.role` attributes. Depending on the measurement they also have `radio.phase`, `radio.decoder`, `radio.outcome`, `radio.command`, `radio.slot` or `radio.node`.

The wrapper makes one exception to withholding child output. A diagnostic matching one of five approved lines can appear verbatim in `radio.stderr`.

Program names match the `radio.program` label. In the table, **SDK** means any process with metrics enabled, including `airsweeper` commands and jobs run through the telemetry wrapper. **Search** means `radio-sync` and `radio-embed`. **Transcription** means `radio-transcribe`. **Shared harvest** is the coordinator for a database-backed plan and reports as `radio-harvest`, as do local and backfill harvest jobs.

| Metric | Unit | Program | Meaning |
| --- | --- | --- | --- |
| `radio.job.active` | jobs | SDK | Number of live jobs. |
| `radio.job.calls.done` | calls | Transcription (OpenVINO) | Complete calls in the transcription queue. |
| `radio.job.calls.failed` | calls | Transcription (OpenVINO) | Calls that have exhausted their attempts. |
| `radio.job.calls.waiting` | calls | Transcription (OpenVINO) | Calls still eligible for work. |
| `radio.job.checks` | checks | `airsweeper`, `radio-harvest`, Search, Transcription | Counter of checks by decoder and outcome. A reader defines what it checks. |
| `radio.job.child.calls` | calls | `airsweeper`, `radio-harvest`, telemetry wrapper | Counter of child invocations by program and outcome. A non-zero or missing exit status is an error. The dashboard shows errors. |
| `radio.job.child.duration` | seconds | `airsweeper`, `radio-harvest`, telemetry wrapper | Counter of time spent in child invocations. Not charted: stage times show where work is slow, and child logs give individual timings. |
| `radio.job.child.restarts` | restarts | `airsweeper`, `radio-harvest` | Counter of reported child program restarts. |
| `radio.job.claims.expired` | claims | Shared harvest | Claims past their expiry on this node. |
| `radio.job.clipped.values` | values | Continuous recorder | Individual I and Q values at or above 0.985 of full scale in magnitude since startup. |
| `radio.job.crashes` | crashes | Shared harvest | Sum of recorded crashes for this node's work in the plan. This is a queue snapshot, not a counter. |
| `radio.job.disk.free` | bytes | Shared harvest, continuous recorder | Free space on the node's spool filesystem. |
| `radio.job.elapsed` | seconds | SDK | Elapsed time of the longest live job. |
| `radio.job.errors` | errors | SDK, when a job fails | Counter of reported job errors, excluding failures already reported by a child job. |
| `radio.job.fetch.bytes` | bytes | Shared harvest | Recorded transfer from shared storage for this node's work. Not charted: this is a plan total, not a transfer rate or a measure of stalled work. |
| `radio.job.files.done` | files | SDK; `radio-harvest` also supplies plan counts | Completed recording jobs. |
| `radio.job.files.errors` | files | Shared harvest | Files in error or with a load error on this node. |
| `radio.job.files.open` | files | Local and shared harvest | Files being worked on locally. |
| `radio.job.files.waiting` | files | `airsweeper` (bench and record), `radio-harvest`, continuous recorder | Files still to finish. Local and shared harvest include open files. Shared harvest includes errors. |
| `radio.job.finish.time` | Unix seconds | Shared harvest | Estimated plan finish timestamp; zero if no estimate is available. |
| `radio.job.gpu.memory` | bytes | Transcription (OpenVINO) | Reported GPU memory use; zero when the model worker exits. |
| `radio.job.heartbeat` | Unix seconds | SDK | Timestamp of the latest metrics measurement. The dashboard shows its age. |
| `radio.job.heartbeat.age` | seconds | Shared harvest | Time since the oldest running claim heartbeat on this node. Not charted: the dashboard uses process heartbeats and per-slot progress to show which process or worker has stalled. |
| `radio.job.input.wait` | seconds | `radio-harvest` | Age of the longest current input read in the process. |
| `radio.job.load.delay` | seconds | Shared harvest | Age of the oldest accepted result on this node that has not been loaded. |
| `radio.job.loss.unknown` | watches | Continuous recorder | Rejected watches with no measured loss count since startup. |
| `radio.job.lost` | events | SDK | Telemetry events lost in the airsweeper dispatcher. |
| `radio.job.lost.samples` | samples | Continuous recorder | Samples the receivers reported lost since startup, only while the total is known. |
| `radio.job.memory` | bytes | SDK on Linux | Resident memory of the process. |
| `radio.job.paused` | flag (0 or 1) | Local and shared harvest | 1 when paused, otherwise 0. |
| `radio.job.temperature` | degrees Celsius | Continuous recorder | Last successful reading from the configured temperature sensor. |
| `radio.job.phase` | jobs | SDK | Number of live jobs by phase. Idle is reported as one when there are no live jobs. |
| `radio.job.publish.bytes` | bytes | Shared harvest | Recorded transfer to shared storage for this node's work. Not charted: the plan total does not show when an accepted result is stuck waiting to load. |
| `radio.job.queue.oldest` | seconds | `airsweeper` (bench, record and queued listen work), `radio-harvest`, Search, Transcription | Age of the oldest outstanding work, zero when none is outstanding. For a finite batch the age starts when the batch becomes available. |
| `radio.job.reader.calls` | calls | `airsweeper` (listen and conversations), `radio-harvest`, Search, Transcription | Counter of reader outcomes: `found`, `empty` or `error`. |
| `radio.job.reader.elapsed` | seconds | Same programs as reader calls | Age of the longest in-flight call for a reader in the process, reset to zero when it ends. |
| `radio.job.results` | results | `airsweeper` (listen and conversations), `radio-harvest`, Search, Transcription | Counter of results reported by reader or decoder. |
| `radio.job.rows` | rows | `airsweeper` (analyse, listen, import and conversations), `radio-harvest`, Search, Transcription | Counter of rows produced or committed, as reported by the job. |
| `radio.job.seconds.done` | seconds | SDK | Processed input duration. Shared harvest reports duration credited to this node. |
| `radio.job.seconds.total` | seconds | Shared harvest | Input duration across the entire plan. Not charted: remaining plan cost and estimated finish are better measures of how much work is left. |
| `radio.job.seconds.waiting` | seconds | Shared harvest, Search | Remaining plan cost for shared harvest. Search sync reports time since its SQLite database or write-ahead log changed. |
| `radio.job.speed` | ratio | SDK after processing input; also Shared harvest and Transcription (OpenVINO) | Input seconds per elapsed second, or plan cost completed per elapsed second for shared harvest. |
| `radio.job.stage.duration` | seconds | SDK, for finished jobs | Histogram of time spent in each stage. |
| `radio.job.watches.rejected` | watches | Continuous recorder | Watches discarded after a receiver read failure or gap since startup. |
| `radio.job.worker.last_progress` | Unix seconds | Local and shared harvest | Timestamp of last progress, adjusted to exclude pauses. The dashboard shows age per slot and ignores zero, which marks a retired slot. |

Structured log event names start with `radio.`. They include `start`, `phase`, `progress`, `slow`, `retry`, `skip`, `failure`, `file_done`, `finish`, `child`, `queue`, `reader` and `reader_error` when applicable. Reader summaries can carry `radio.decoder.version`, `radio.decoder.build`, `radio.results`, `radio.duration`, `radio.calls`, `radio.checks.passed` and `radio.checks.failed`. A phase change triggers `progress` immediately. Regular checks report changes in completed files or calls and send a heartbeat every five minutes if nothing changes. The gauges still update at every check.

A shared harvest also reports `reader_error` with the reader in `radio.decoder` and the error class in `radio.reason` when a reader fails a recording.

For timed child programs, `child` reports failures, restarts, diagnostics and runs lasting at least 60 seconds. Count all runs with the child metrics, not the log. The job span gives totals by program, for example `radio.child.python.runs`, `radio.child.python.failures` and `radio.child.python.seconds`. Unrecognised programs share the name `native`. Errors omit message text and command arguments. A recording name can still appear in `radio.recording`.

The [job dashboard](job-dashboard.md) shows queues, reader outcomes and traces. Transcription, search and conversation jobs also report progress when telemetry is enabled. Transcription sends aggregate counts and timings, not transcript text.

## Monitor RF health

Set `AIRSWEEPER_RF_HEALTH_DIR` for `record` and `analyse` to an existing Prometheus node exporter textfile directory. The commands must be able to write it and the exporter must be able to read it. Use a separate directory for each catalogue. This export is independent of OpenTelemetry.

Each gauge describes the latest capture in a comparable slice. The `radio_slot` label is the catalogue's radio row number; `slice_slot` follows the first insertion order for that radio. A change in gain, sample rate or usable width starts a different slice. Analysing an older recording does not replace a newer reading. The files contain capture times and slot numbers, not radio names, frequencies, recording names or decoded data.

| Metric | Meaning |
| --- | --- |
| `airsweeper_rf_dropped` | Samples dropped during capture, omitted when the source cannot measure them. |
| `airsweeper_rf_capture_timestamp_seconds` | Capture end time as Unix seconds. |
| `airsweeper_rf_floor_db` | Noise floor in dB per survey bin. |
| `airsweeper_rf_clip` | Fraction of clipped I and Q values. |
| `airsweeper_rf_overload` | `1` if clipping exceeds the artefact detector's threshold, otherwise `0`. |
| `airsweeper_rf_floor_timestamp_seconds` | End time of the capture used for the analysis, as Unix seconds. |

Load the [RF rules](https://github.com/m7kni/airsweeper/blob/main/deploy/airsweeper-rf-health.rules.yml) in Prometheus to compare a fresh floor with its rolling history. Match the freshness window to your sweep revisit time and analysis delay. Check the radio and its gain before treating a shift as an aerial fault. If you see `Could not write RF health metrics`, check the directory and its permissions. To stop exporting, unset the variable and remove the `airsweeper-rf-*.prom` files. Clear those files before using the directory with a replacement catalogue.

## Profile CPU use on Linux

Run the [OpenTelemetry eBPF profiler](https://github.com/open-telemetry/opentelemetry-ebpf-profiler) on the host under its own permissions. Check its kernel and Python support first. It samples stacks across processes, so use it only where you have permission to profile every process it covers. Send profiles to a separate profile receiver. The collector example above accepts only the three application signals.

Run the same synthetic benchmark with and without profiling. Compare elapsed time, then look for the functions using CPU during the slow stage. No profiler library is installed in airsweeper.

The collector example was checked with the detector list. The process and error tests use synthetic recordings and a local receiver. Host profiling has not been tested here.

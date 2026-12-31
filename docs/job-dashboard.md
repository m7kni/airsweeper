---
description: Follow recording jobs and decoder checks in Grafana.
kind: guide
reader: operator
---

# Follow jobs in Grafana

Use a Grafana installation that accepts the v2 dashboard resource with tabs. In **Dashboards**, choose **New**, **Import**, then upload [the dashboard JSON](https://github.com/m7kni/airsweeper/blob/main/deploy/airsweeper-jobs.json) from your checkout. Select your Prometheus, Loki, Tempo and Pyroscope data sources in the dashboard selectors. Save those selections as defaults.

Install the optional SDK and set the HTTP base URL of your OpenTelemetry receiver in the environment of each process. For example, with a local collector, run this from a checkout.

```sh
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
uv run --extra otel python -m airsweeper.telemetry --service airsweeper -- python -V
```

The wrapper measures one command. Programs using the recording API also report individual phases and check counts. Without a configured endpoint the module stays idle. Keep recording names and diagnostic logs in a private backend.

Forward OTLP metrics with standard Prometheus unit and counter suffixes. Preserve the `radio_program` and `radio_role` labels and copy the resource attribute `service.instance.id` to the `service_instance_id` metric label. Each process needs a distinct instance ID. Leave the SDK default in place to generate one automatically. Route logs to Loki with service name and namespace labels and structured metadata, and traces to Tempo. For profiles, configure a separate profiler such as Alloy with the same service name. Profiles are matched by service and time window. Unconfigured signals leave their panels empty.

Job totals include workers that export only once, when they exit. The panels subtract each series' value at the start of the query window from its last sample in that window. A series with no value at the start counts from zero. The per-second panels divide that difference by the window length and require a Prometheus backend that accepts duration literals as numbers.

Do not reuse a fixed `service.instance.id` across process runs, including through a static alias in `OTEL_RESOURCE_ATTRIBUTES`. If a process restarts with the same ID, its counters can reset within the same series. The dashboard's subtraction does not correct for resets and can undercount work or report negative values. It also cannot count work that was never exported.

For **Telemetry delivery failures (all programs)**, also copy `service.namespace` and `service.name` to `service_namespace` and `service_name`. Enable [SDK delivery metrics](telemetry.md#tell-local-losses-from-delivery-failures) for the commands you want to monitor. An empty panel does not confirm delivery.

Choose a program in **Overview**. If its queue stops moving:

1. Check **Health and telemetry** for a pause before treating old worker progress as a stall. A retired slot disappears when it reports zero. Compare crashes and expired claims with free spool space and the delay before results load.
2. In **Jobs and queue**, compare the age of the oldest work with the number of files open. For OpenVINO transcription, check waiting and failed calls alongside GPU memory. Shared harvest measures completed plan cost per second. See [queue units](telemetry.md#metrics-and-events).
3. In **Stages and decoders**, compare the longest running reader calls with their outcomes. A short call can finish between samples without ever showing a positive age. Check child failures and restarts in **Health and telemetry**, then use **Logs and traces** to investigate.

## Machines, passes and recorders

Keep `radio_node`, `radio_plan` and `radio_recorder` on the metrics. Select all programs to see both the [recorder readings](telemetry.md#follow-a-recorder) and [harvest snapshots](telemetry.md#relay-harvest-snapshots). Enable snapshots on each coordinator or [observe the queue](telemetry.md#observe-a-running-queue) without restarting workers. Only coordinators supply machine readings. The ordinary job heartbeat alone does not supply these readings.

Compare the one minute load with the processor count for each node. Memory is physical capacity, not free space. For open recordings the dashboard takes the latest report for each plan, excludes paused plans and adds the remaining plans together. An open pass is already included in the passes left. The progress panel shows the age of the last known advance per active plan. An unknown time leaves a gap. These queries were checked with invented plans in Prometheus, not a running harvest.

**Files waiting** and **Input remaining** in **Overview** combine local jobs with one report per active shared plan. Keep `radio_node` on coordinator job gauges or those copies will count as local jobs. **Queue estimates** shows a row per process. Do not add those rows together. Use **Harvest plan estimates** in **Machines, passes and recorders** for one row per active plan. It uses the slowest projected finish in that plan, not the average cost speed. A plan with too little pass history has no finish time. **Queue finish** in **Overview** takes the latest estimate across local jobs and active plans.

For a recorder, check the state before interpreting a flat line. Saved time and bytes advance only when a capture is saved. A retry can leave them unchanged. Compare missing samples with the sample rate to judge how much time is missing.

## Import job alerts

On a self-managed Grafana server, use file provisioning, not dashboard import. Start with a copy of `deploy/airsweeper-alerts.json`. The example assumes one installation per Prometheus data source.

1. In **Connections**, open the Prometheus data source that receives the job metrics. Replace every `job-prometheus` in the copy with its UID, not its display name. Leave `__expr__` alone. Change `orgId` if your organisation is not number 1.
2. Set the limits in each rule's query A (`expr`). Disk space is in bytes: `50000000000` means 50 GB. The heartbeat limit is `600` seconds for both harvest and viewer. Allow for slow workers before reducing the progress limit of `7200` seconds. The extra wait (`for`) is zero because the queries already check elapsed time.
3. Check your notification policies before enabling the rules. The file supplies no contact point. Put the copy in the `alerting` directory under Grafana's provisioning directory and restart Grafana. In **Alerting**, open **Alert rules** and check the **Job health** group in **airsweeper** after a minute. Edit the provisioned copy and restart to change the limits later.

The harvest rule uses the latest heartbeat per role and `radio_node`. Preserve that label if several nodes report to the same data source. A drained queue or a paused harvest stays quiet. The viewer rule watches the most recent heartbeat across viewer restarts.

Keep `radio_slot` on worker progress and preserve the same process labels on the heartbeat and pause gauges. The worker rule remembers progress and pause state for three hours so it can still fire two hours after a worker disappears. If you raise the progress limit, keep the lookback longer than that limit. A zero progress report retires a slot. A missing pause reading or a newer process heartbeat also keeps the old slot quiet.

For export failures, enable [SDK delivery metrics](telemetry.md#tell-local-losses-from-delivery-failures) with `OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED=true`. Forward classic histogram counts and keep `error_type` and `http_response_status_code`. The rule checks for a new failed batch in the last ten minutes, including the first report from a short job. It compares each process with its previous count over the preceding day. Use a data source limited to these jobs, as SDK metrics can also come from unrelated services. If no metrics get through, this rule cannot report the failure.

For viewer request failures, keep `radio_viewer_request_kind` and `error_type` on the HTTP request duration histogram. The rule looks for a new server error or unhandled exception in the last ten minutes. A missing page, a cancelled request or an error in another service does not count. Without viewer request metrics the rule stays quiet.

A stopped harvest with work left is visible for an hour after its last report, and a missing viewer for a day. Beyond those windows the rules return to normal, just as they do for a viewer that never ran. Check telemetry delivery separately if you need to detect longer outages.

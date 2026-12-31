---
description: Every setting in config.toml, with its default.
kind: reference
reader: operator
---

# Settings

Settings are read from `config.toml` in the data folder. Optional tables can be omitted. A name that airsweeper does not know is an error, so a spelling mistake does not go unnoticed.

Before upgrading, add each non-loopback name or IP address you use to reach the page or viewer to `hosts` under `[web]` or `[viewer]` respectively. Otherwise the service returns HTTP 403. For example, use `hosts = ["radio.example", "192.0.2.10", "2001:db8::5"]`. Leave out schemes, ports and brackets. Both services always accept `localhost` and loopback addresses.

```toml
country = "generic"        # or a country pack, such as "uk"
bandplan = ""              # optional band plan file

[storage]
reserve_gb = 20            # always left free on the disk
limit_gb = 0               # most that recordings may take; 0 is no limit
lossless = false           # true keeps 16-bit samples where 8 bits would do
keep_raw = false           # true also keeps the uncompressed staging file
delete_oldest = false      # true deletes the oldest analysed samples when room runs out
collection = ""            # optional private collection folder

[analysis]
memory_mb = 2048           # examination data limit in MiB
time_factor = 10.0         # examination time budget, at least 300 seconds

[web]
listen = "127.0.0.1"       # the container sets this to every address
port = 8080
hosts = []                 # additional names and addresses for the page
share_samples = false      # true lets the page hand out pieces of recordings

[viewer]                   # optional: see "Set up the viewer"
listen = "127.0.0.1"
port = 8090
hosts = []                 # additional names and addresses for the viewer
read_dsn_file = ""         # file with a PostgreSQL connection string that can only read
edit_dsn_file = ""         # another for edits; empty turns editing off
copies = ""                # private folder for cleaned copies and exports, separate from all roots
cleaner = []               # Python and model for cleaned copies, see "Give the viewer its files"
live = ""                  # address of a live radio service, such as "http://192.0.2.10:8091"
live_streams = false        # opt in only when both services use loopback

[viewer.ml]                # optional local waveform comparison, outside the image
waveform_directory = ""    # trusted tools directory, empty turns off comparison

[viewer.roots.audio]       # also older_audio, clips, spectrums, pictures and examples
prefix = "/old/audio"      # how these paths start in the database
folder = "/mnt/audio"      # where the same files are on this machine

[live]                     # optional: see "Use live radio"
listen = "127.0.0.1"
port = 8091
hosts = []                 # host names, besides IP addresses, that the service answers to
labels = []                # radios that may be used live
warning_s = 60             # notice for a live user before an announced recording
idle_s = 60                # a radio that nobody uses is given back after this long
longest_s = 600            # longest recording on request

[content]
store_for = []             # types whose messages are stored: read "Law and privacy" first

[dmr]                      # optional
keyring_file = ""          # private file of your own DMR access words

[location]                 # optional: sorts possible users of a channel by distance
latitude = 0.0
longitude = 0.0

[[radio]]                  # optional: see "Radios"
label = "roof"             # letters, digits and hyphens
driver = "airspy"          # see Radios for the full list
serial = ""
rate_hz = 0                # 0 is the best rate of the radio
gain = "auto"              # or a number on radios other than SDRplay
low_hz = 0                 # 0 is the limit of the radio
high_hz = 0

[[pass]]                   # without any, two passes over everything: 10 s, then 60 s
name = "evening"
ranges_mhz = [[118, 137], [430, 440]]
seconds = 30               # on each slice
visits = 1                 # how often to go round
gain = "auto"              # leave out to use the setting of the radio
```

The following settings use the table names shown above. There is no default location or radio table. Without a `pass` table the two default passes run. `latitude` and `longitude`, `label` and `driver`, and `name` are required when their respective tables are present.

| Setting | Default | Meaning |
| --- | --- | --- |
| `country` | `generic` | Country pack. |
| `bandplan` | `""` | Local band plan file, relative to the data folder unless absolute. See [band plans](country-packs.md). |
| `storage.reserve_gb` | `20` | Disk space kept free. |
| `storage.limit_gb` | `0` | Recording limit in GB; zero means no limit. |
| `storage.lossless` | `false` | Keep 16-bit samples in the archive. |
| `storage.keep_raw` | `false` | Keep the raw sample file beside the checked archive. Both count towards the recording limit. |
| `retention.enabled` | `false` | Allow explicit changes to [managed IQZ copies](operations.md#manage-wideband-copies). Requires `storage.delete_oldest = false`. |
| `retention.budget_mb` | `0` | Wide copy budget in decimal MB. Zero means unlimited. |
| `retention.ttl_hours` | `0` | Lifetime from capture time in hours. Zero means no expiry. |
| `retention.pass_hours` | `[]` | Pairs of pass name and lifetime overriding `ttl_hours`. |
| `retention.pin` | `[]` | Recording names whose wide copies cannot expire. |
| `retention.auto_pin` | `[]` | Keep wide copies containing `decoded`, `unknown` or `rare` signals. Rare means at most one visit or not yet merged. |
| `storage.delete_oldest` | `false` | Delete oldest analysed samples to make room. |
| `storage.collection` | `""` | Private collection folder, relative to the configuration file. See [the collection guide](operations.md#keep-a-personal-signal-collection). |
| `dmr.keyring_file` | `""` | Private file of access words for DMR systems you run or may test. See [your own access words](listen.md#use-your-own-access-words). |
| `analysis.memory_mb` | `2048` | Data limit per examiner in MiB. Preparation uses a separate 1,024 MiB limit. |
| `analysis.time_factor` | `10.0` | Examination budget in multiples of the recording length, with a minimum of 300 seconds. |
| `web.listen` | `127.0.0.1` | Page listen address. |
| `web.port` | `8080` | Page port. |
| `web.hosts` | `[]` | Additional names and IP addresses accepted by the page. |
| `web.share_samples` | `false` | Allow browsers to download samples. |
| `web.conversation_database`, `web.conversation_dsn_file`, `web.conversation_audio`, `web.conversation_copies` | `""` | Accepted for [old configurations](viewer/replacing-old-pages.md#older-commands) only. These do not enable private pages. |
| `viewer.listen` | `127.0.0.1` | Viewer listen address. See [Set up the viewer](viewer/setup.md). |
| `viewer.port` | `8090` | Viewer port. |
| `viewer.reference_plan` | `"generic"` | Country pack or local band plan for the [reference strip](viewer/sweep.md#explore-the-band). It does not change the survey. |
| `viewer.mcp.enabled` | `false` | Enable the [local MCP adapter](viewer/api.md#connect-a-local-mcp-client). |
| `viewer.hosts` | `[]` | Additional names and IP addresses accepted by the viewer. |
| `viewer.read_dsn_file` | `""` | PostgreSQL connection file for reading. The viewer does not start without it. |
| `viewer.edit_dsn_file` | `""` | PostgreSQL connection file for edits. Empty turns editing off. See [Edits and backup](viewer/edits-and-backup.md). |
| `viewer.upgrade_dsn_file` | `""` | Separate owner connection file for the [last-load change at viewer start](viewer/deploy.md#apply-the-last-load-change-at-viewer-start). Leave both upgrade settings empty for manual upgrades. |
| `viewer.upgrade_volume` | `""` | Directory on the database filesystem for the free space check. Required with `upgrade_dsn_file`. |
| `viewer.roots.audio.prefix`, `viewer.roots.audio.folder` | `""` | `prefix` and `folder` of the audio files. See [Give the viewer its files](viewer/files.md). |
| `viewer.roots.older_audio.prefix`, `viewer.roots.older_audio.folder` | `""` | The same for a second place that audio was stored in. |
| `viewer.roots.clips.prefix`, `viewer.roots.clips.folder` | `""` | The same for [clip sets](viewer/clip-format.md), which hold signal clips and spectrums. |
| `viewer.roots.spectrums.prefix`, `viewer.roots.spectrums.folder` | `""` | Not used. Spectrums are read from the clip sets. |
| `viewer.roots.examples.prefix`, `viewer.roots.examples.folder` | `""` | Prefix and read-only folder for [published examples](viewer/files.md#published-examples). |
| `viewer.roots.pictures.prefix`, `viewer.roots.pictures.folder` | `""` | `prefix` and read-only `folder` for [satellite pictures](viewer/files.md#satellite-pictures). |
| `viewer.copies` | `""` | Private folder for cleaned copies and exports. Keep it outside every `viewer.roots` folder. It must not contain any of them either. |
| `viewer.export_limit_bytes` | `17179869184` | Total bytes for [finished exports](viewer/export.md#limits), including their row records. Must be positive. |
| `viewer.cot_host`, `viewer.cot_port` | `""`, `8087` | Literal local IP and UDP port of the [Cursor on Target listener](viewer/local-exports.md#public-positions). |
| `viewer.cot_positions` | `false` | Separate permission to send checked public positions from a selected export. |
| `viewer.mqtt_host`, `viewer.mqtt_port` | `""`, `1883` | Literal local broker address for [manual sensor snapshots](viewer/local-exports.md). |
| `viewer.mqtt_tags`, `viewer.mqtt_names` | `[]`, `[]` | Exact manual tags and operator names allowed to publish readings. |
| `viewer.alert_targets` | `[]` | [Local alert destinations](viewer/edits-and-backup.md#local-webhook) with optional authentication and ntfy mode. |
| `viewer.alert_webhook` | `""` | Optional local HTTP or HTTPS listener for [alert summaries](viewer/edits-and-backup.md#local-webhook). An empty value keeps delivery off. |
| `viewer.map_file` | `""` | Local PMTiles archive for the offline [map](viewer/map.md). |
| `viewer.embedding_file` | `""` | Private settings for [meaning search](viewer/search-coverage.md). Empty leaves the service unavailable. |
| `viewer.cleaner` | `[]` | The Python program and the model file that make cleaned copies. Empty turns cleaning off. |
| `viewer.live` | `""` | Address of a live radio service. See [Use live radio](viewer/live.md). |
| `viewer.live_streams` | `false` | Enable [local streaming](viewer/live.md#local-streaming) for a browser, viewer and live service on the same computer. |
| `viewer.ml.waveform_directory` | `""` | Trusted local tools directory for [waveform comparison](viewer/signal.md). Empty turns it off. |
| `viewer.auth.mode` | omitted | Authentication mode, `proxy` or `token`. See [sharing the viewer](viewer/deploy.md#share-the-viewer). |
| `viewer.auth.trusted_proxy` | omitted | Trusted proxy network in CIDR form for proxy mode. |
| `viewer.auth.identity_header` | omitted | Header replaced by the trusted proxy in proxy mode. |
| `viewer.auth.identities` | omitted | Map of proxy identities to `owner` or `reader`. |
| `viewer.auth.owner_token_file` | omitted | Private owner token file for token mode. |
| `viewer.auth.reader_token_file` | omitted | Private reader token file for token mode. |
| `viewer.rate_limits` | `{}` | Per-client request limits by group. See [request limits](viewer/deploy.md#limit-expensive-requests). |
| `viewer.rate_limits.audio` | omitted | Playback and audio request limit. |
| `viewer.rate_limits.pictures` | omitted | Picture request limit. |
| `viewer.rate_limits.redecode` | omitted | Clip redecoding request limit. |
| `viewer.rate_limits.rules` | omitted | Rule preview request limit. |
| `viewer.rate_limits.alerts` | omitted | Alert preview request limit. |
| `viewer.rate_limits.meaning` | omitted | Meaning query limit. |
| `viewer.rate_limits.live` | omitted | Live status and stream start limit. |
| `viewer.faro.url` | `""` | Browser report collector URL. Empty turns reporting off. See [browser reports](viewer/deploy.md#browser-reports). |
| `viewer.faro.name` | `"airsweeper"` | Application name in browser reports. |
| `viewer.faro.environment` | `"production"` | Environment name in browser reports. |
| `viewer.faro.sampling_rate` | `1.0` | Fraction of sessions selected for browser reports. |
| `viewer.faro.tracing` | `false` | Include browser request spans. |
| `viewer.faro.replay` | `false` | Include masked session replay. |
| `viewer.faro.replay_sampling_rate` | `1.0` | Fraction of selected sessions to replay when enabled. |
| `viewer.faro.full_text` | `false` | Include control and typed search text in replay. |
| `live.listen` | `127.0.0.1` | Listen address of the live service. `AIRSWEEPER_LISTEN` overrides it. |
| `live.port` | `8091` | Port of the live service. |
| `live.hosts` | `[]` | Additional host names accepted by the live service. |
| `live.labels` | `[]` | Labels of the radios that may be used live. The service does not start without one. |
| `live.warning_s` | `60.0` | Seconds of notice that a live user gets before a recording that was announced with `--at`. |
| `live.idle_s` | `60.0` | Seconds without a listener or a recording after which a radio is given back. |
| `live.longest_s` | `600.0` | Longest recording on request, in seconds. |
| `content.store_for` | `[]` | Types whose messages may be stored. |
| `location.latitude` | required | Latitude used to sort the licence register. |
| `location.longitude` | required | Longitude used to sort the licence register. |
| `radio.label` | required | Radio label. |
| `radio.driver` | required | See [Radios](radios.md) for supported drivers and which libraries the image includes. |
| `radio.soapy_driver` | omitted | Exact SoapySDR module. Omit for the original bladeRF float format. HackRF requires native CS8. Other explicit modules require native CS16. |
| `radio.allowed_drivers` | `["bladerf"]` | Names of permitted modules. Listing one does not select it. |
| `radio.channel` | `0` | Receive channel number, starting at zero. Non-zero settings require an explicit module. |
| `radio.device_args` | `{}` | Private string selection arguments. Do not include `driver`, `serial`, `label` or keys containing `bias`. For a local RSPduo use `{ mode = "ST" }` for one tuner or `{ mode = "DT" }` for both. The `remote` module requires a `remote` endpoint and can contact it during planning. |
| `radio.stream_args` | `{}` | Only for `remote`. The keys `"remote:mtu"` and `"remote:window"` take positive integers below 2147483648. |
| `radio.bias_t` | omitted | Aerial power must stay off. Remove `bias_t = true` before upgrading, including on Airspy. Otherwise the settings file is rejected. Omit the key on radios without this control. |
| `radio.agc` | omitted | `true` enables hardware gain control and skips sweep gain probes. On SDRplay, it controls IF only and allows a fixed `rfgr`. SDRplay leaves IF AGC off by default. On other SoapySDR radios, `true` overrides manual gain and cannot be combined with `gains`. Omit on devices without adjustable gain mode. |
| `radio.antenna` | omitted | SoapySDR aerial name, as listed by the module. |
| `radio.antenna_port` | omitted | Index in that channel's list of aerials, starting at zero. If you specify both, the name and index must agree. |
| `radio.ppm` | omitted | Frequency correction in parts per million. SoapySDR accepts fractions. RTL-SDR needs a whole number. |
| `radio.bandwidth_hz` | omitted | Positive SoapySDR filter width. SDRplay accepts up to 8000000 Hz with one tuner. RSPduo dual mode defaults to its limit of 1536000 Hz. |
| `radio.fm_notch` | omitted | SDRplay only. Set `true` to enable the RF notch filter or `false` to disable it. |
| `radio.dab_notch` | omitted | SDRplay only. Set `true` to enable the DAB notch filter or `false` to disable it. |
| `radio.gains` | `{}` | SoapySDR stage gains, for example `{ lna = 8, mixer = 2, vga = 4 }`. HackRF accepts only `lna` and `vga`. For SDRplay set `rfgr` and `ifgr` together, or only `rfgr` with `agc = true`. See [SDRplay gain reductions](radios.md#sdrplay-gain-reductions) for available steps. |
| `radio.direct_sampling` | omitted | RTL-SDR only: `0` off, `1` I or `2` Q. The installed program must support the selected input. |
| `radio.clock_source` | omitted | SoapySDR reference clock: `internal`, `external` or `gpsdo`. |
| `radio.time_source` | omitted | SoapySDR timing reference: `internal`, `external` or `gpsdo`. Selection does not prove lock or synchronise devices. |
| `radio.ka9q_group` | required for `ka9q` | Private IPv4 multicast group of an existing F32LE IQ stream. Reception joins this group. |
| `radio.ka9q_port` | required for `ka9q` | Destination port, 1 to 65535. |
| `radio.ka9q_ssrc` | required for `ka9q` | Positive 32-bit RTP source number. |
| `radio.ka9q_centre_hz` | required for `ka9q` | Fixed centre frequency of the incoming stream. Set `rate_hz` to its complex sample rate too. |
| `radio.serial` | `""` | Radio serial. |
| `radio.pre_trigger_s` | `30.0` | Seconds of IQ history for live clips and the interactive agent. Zero disables history. Live clips include up to half their requested duration from history. |
| `radio.history_bytes` | `512000000` | Maximum bytes of IQ history on this radio. The agent stores eight bytes per sample. Live use keeps the native sample format. |
| `radio.rate_hz` | `0` | Sample rate; zero selects the radio's best rate. Above 2000000 samples per second use one RSPduo tuner. |
| `radio.gain` | `"auto"` | Automatic or numeric gain. SDRplay accepts only `"auto"` here. Set fixed reductions in `radio.gains`. |
| `radio.antenna_type` | empty | Generic antenna type: `dipole`, `monopole`, `biconical`, `loop`, `discone`, `yagi` or `vertical`. No identifying model text. |
| `radio.acq_scale_factor` | absent | Positive acquisition scale factor for converting IQ to real power. Set only with known attenuation. |
| `radio.attenuation_db` | absent | Input attenuation in dB, zero or more. Set with `acq_scale_factor`. Neither setting changes radio controls. |
| `radio.low_hz` | `0` | Lower frequency limit; zero uses the radio limit. |
| `radio.high_hz` | `0` | Upper frequency limit; zero uses the radio limit. |
| `pass.name` | required | Pass name. |
| `pass.ranges_mhz` | `[]` | Frequency ranges. Overlapping ranges are swept as one. |
| `pass.seconds` | `10.0` | Seconds per slice. |
| `pass.visits` | `1` | Number of visits. |
| `pass.gain` | `""` | Empty uses the radio gain; otherwise automatic or numeric gain. Leave empty or use `"auto"` for passes that can use SDRplay. |
| `pass.aviation` | `false` | Adjust slices and add recordings where needed to cover [DME channels](#aviation-passes). |

SoapySDR controls also apply to `sdrplay` when the selected module supports them. If you see `unsupported radio settings`, remove the named controls. A control the driver cannot apply can prevent opening or recording, even if you specified `false` or zero. See [both RSPduo tuners](radios.md#both-rspduo-tuners) for the paired settings.

Local paths under `viewer` are absolute or relative to the settings file's folder. A root's `prefix` matches the path stored in the database literally.

When the disk reaches its limit, catalogue recording pauses. This limit does not cover `record-duo` output. Nothing is deleted unless `delete_oldest` is on.

**Downloads from the page.** By default only a browser on the same computer can download a piece of a recording. In a container, airsweeper cannot tell your browser from another computer, so it refuses every download there. Set `share_samples = true` if only you can reach the port, as with the `compose.yml` that comes with airsweeper, or use `airsweeper cut`.

**8-bit samples.** Only 16-bit integer recordings that pass the noise and clipping checks can be scaled to 8 bits. The archive stores the scale. Compression savings vary. Set `lossless = true` to keep all 16 bits.

**Keeping raw samples.** Normally the checked archive becomes the recording. Verification reads the raw samples and the archive again, so allow time and space for both. At 10 million complex samples per second, keeping 16-bit I and Q adds 2.4 GB per minute on top of the archive. Add this to the plan estimate. A held file stays held if you later turn the option off. `remove` and `delete_oldest` act on the file named by the sidecar, not a separately held raw file. Such files still count towards the limit and can keep recording paused. Recovery reports samples found beside a removal marker and leaves them alone.

**Location.** It stays in this file. It is used on your own computer to sort the licence register, and is never sent anywhere or written into a recording.

## Upgrade SDRplay gain settings

Local SDRplay and SDRplay through SoapyRemote reject numeric gain, including `gain = 0`. Before upgrading, remove numeric `gain` from each SDRplay `[[radio]]` and each `[[pass]]` that can use it. To start with fixed reductions, replace the numeric setting on the radio with `gains = { rfgr = 0, ifgr = 40 }`. This is a starting point, not a conversion of the old value. For automatic sweep probes, leave `gains` unset and omit `gain` or set `gain = "auto"`.

Remove numeric gain overrides from command lines and agent settings or requests, including `agent --gain`. Set the stages on the radio instead. For live tune requests, use `rfgr` and `ifgr` rather than numeric `gain`. See [Use live radio](viewer/live.md) for request fields. Other radios still accept their existing gain settings.

## Aviation passes

Every pass checks UAT at 978 MHz and Mode S at 1090 MHz when you include those
frequencies. A full channel in one slice from any radio counts as coverage.
An ordinary pass also reports any requested distance measuring equipment (DME)
channels that no planned slice covers. To fill those gaps, set `aviation = true`
in the relevant `[[pass]]` table. The name alone has no effect.

```toml
[[pass]]
name = "air"
ranges_mhz = [[960, 1216]]
aviation = true
```

The example includes all 256 whole MHz channels from 960 to 1215 MHz. The upper
end of a range is excluded. A radio needs at least 400 kHz of usable width
to give a channel 200 kHz on each side in one recording. The planner warns if
no radio covers a requested channel. At 200 kHz or below, planning stops
because the slices cannot advance with the required overlap.

Run `airsweeper plan` before recording. Moving slice boundaries can close gaps
without extra recordings. Any extra slices take time and disk space on every
visit, and the estimates include them. Changing `aviation` starts a separate
pass. Leave it off to resume an ordinary sweep.

## Environment

| Variable | Meaning |
| --- | --- |
| `AIRSWEEPER_DMR_KEYRING` | path of the private [DMR keyring](listen.md#use-your-own-access-words). `dmr.keyring_file` overrides it. |
| `AIRSWEEPER_DATA` | the data folder. The container uses `/data` |
| `AIRSWEEPER_LISTEN` | overrides `listen` for the web page, viewer and live service |
| `AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE` | `1` enables automatic local SDRplay discovery and lets the container start the vendor service with a supplied kit. It does not install the kit. Set it only after accepting the licence. See [Add the SDRplay API](extra-decoders.md#add-the-sdrplay-api). |
| `AIRSWEEPER_RF_HEALTH_DIR` | optional directory for [RF health metrics](telemetry.md#monitor-rf-health). |

`--data` on the command line overrides `AIRSWEEPER_DATA`.

---
description: Write, check and use your own band plan without changing the installed package.
kind: guide
reader: operator
---

# Band plans and country packs

Use a local band plan to name frequency ranges that the bundled plans do not cover. You can use the same file for sweep planning, analysis and the page.

## Write a plan

Copy the [commented template](https://github.com/m7kni/airsweeper/blob/main/docs/examples/bandplan.toml) to a file outside the installed package, such as `plans/local.toml` in your data folder. Its labels and ranges are invented, not allocations.

Each `[[band]]` table has these settings. Bands can touch but must not overlap. Gaps are fine.

| Setting | Default | Meaning |
| --- | --- | --- |
| `low_hz` | required | Inclusive lower bound in whole Hz, at least zero. |
| `high_hz` | required | Exclusive upper bound in whole Hz, greater than `low_hz`. |
| `name` | required | Non-blank name of the band. |
| `types` | `[]` | Expected type IDs from `airsweeper detectors`. |
| `raster_hz` | `0` | Channel step in Hz; zero means no fixed step. |
| `offset_hz` | `0` | Shift of the channel grid in Hz. A non-zero value requires a positive `raster_hz`. |
| `raster_overrides` | `[]` | For bands with different grids by signal type, a list of `[type, spacing_hz, offset_hz]` entries. Use each type at most once, list it in `types` and give it positive spacing. |
| `source` | `""` | Source of the band information. |

With no fixed channel step for a type, the plan can give a hint, but not a likely name. A fixed step lets it suggest a likely name when the measured waveform also fits. A plan never gives a measured or decoded name.

## Check and use it

From the folder that contains the file you want to check, run:

```sh
airsweeper check-bandplan --bandplan local.toml
```

This lists the ranges and their names without opening a radio or writing to the catalogue. If a band is wrong, the message names the file, the entry and the reason. A syntax error gives its position when available.

To keep using the file, put it in your data folder as `plans/local.toml` and add this above any tables in `config.toml`:

```toml
bandplan = "plans/local.toml"
```

A relative setting is read from the **data folder**, even if `--config` points elsewhere. `--bandplan FILE` overrides that setting for one command and resolves relative paths from the working directory. Leave both unset to use the band plan in the `country` pack. An external plan replaces its bands, not its channel names, allocation table or licence register.

`airsweeper plan` shows the local bands that overlap the sweep. `airsweeper analyse` uses the selected plan for new results, and the page shows its bands. Restart the running processes after editing the file. To apply new naming hints to evidence already in the catalogue, run `airsweeper reanalyse --names` with the same settings.

### Under Compose

Keep the file under `/data` in the container, or add a read-only bind mount to the `airsweeper` service's existing `volumes` list:

```yaml
- ./plans:/plans:ro
```

With that mount, a file at `./plans/local.toml` on the host is `/plans/local.toml` inside the container. Make sure the container can read it, then check and select the **container** path:

```sh
docker compose run --rm airsweeper check-bandplan --bandplan /plans/local.toml
```

Set `bandplan = "/plans/local.toml"` in the `config.toml` under `/data` and restart the service. Host paths that are not mounted into the container are not visible to it.

## Add local bands and bookmarks to a pack

To keep the rest of a plan, use an overlay instead of the `bandplan` setting. Make a folder called `packs/trial` and put this `pack.toml` inside it:

```toml
version = 1
id = "trial"
source = "Invented example"
licence = "Private example"
extends = "generic"
```

The ID must match the folder name. Start with a lower-case ASCII letter or digit. You can also use underscores and hyphens after the first character. Installed packs take precedence, so choose a new ID. Give the actual source and terms for your files.

Add `bandplan.toml` in the same folder using the format above. Each local range replaces only the part it covers. The original bands keep their names and channel grids outside those ranges. For bookmarks alone, omit this file.

To add channel names, put an optional `channels.toml` beside the manifest. For example:

```toml
[[group]]
source = "Invented example"
slack_hz = 500
channels = [[70480000, "Test channel"]]
```

Use whole Hz and list each centre once per file. A local entry replaces the name and tolerance at the same centre. The closest channel within its tolerance wins, including the limit.

From the directory containing `packs`, run:

```sh
export AIRSWEEPER_PACKS="$PWD/packs"
airsweeper check-bandplan --country trial
```

The command checks the manifest, bands and channels. To keep using the pack, set `country = "trial"` in `config.toml` and give each process the same absolute path in `AIRSWEEPER_PACKS`. Restart after editing. An explicit `bandplan` file still replaces all bands, including the overlay, but keeps the selected channels.

### Start without a base pack

Omit `extends` and supply `bandplan.toml` to make a standalone pack. An overlay can extend one standalone pack, installed or local. It inherits that pack's reference tables. These are suggestions, never evidence.

A standalone pack can include `allocations.json` with a `bands` array of `[low_hz, high_hz, service, primary]` rows. Use the same range limits as for bands, a service name and a boolean. Services may overlap.

For an offline register, set `register = "reduced"` and, for example, `organisation_tokens = ["example"]` in the manifest. Use lower-case words. Only names matching a listed word and passing the personal title check can appear. Without tokens, all names stay blank. Omit personal data and positions from the input. The local reader discards positions.

Use `register.csv.zst`: a Zstandard compressed UTF-8 CSV with a comment ending in the file date, then the header below. Sort by increasing frequency, use one line per row and leave unused fields empty.

```csv
freq_hz,width_hz,emission,licence,erp_dbw,erp_type,height_m,lat,lon,organisation
```

The reference tables load on first lookup. Selecting a pack never downloads anything. Only the installed `ofcom-wtr` adapter accepts `register_url`, for the explicit `fetch-register` command. That command is not a way to refresh local packs.

## Contribute a plan

Cite the source for each band and confirm that its terms allow redistribution. Use published documents and omit personal data. Do not copy from a database whose terms forbid it, such as RadioReference.

A bundled country pack is a folder under [`src/airsweeper/data/packs/`](https://github.com/m7kni/airsweeper/tree/main/src/airsweeper/data/packs). Include a standalone `pack.toml` as above. Its `bandplan.toml` uses the same schema as your local file. Before proposing a pack, check that file with `check-bandplan` and add a `NOTICE.md` explaining its sources and terms. Channel names, allocations and licence registers are separate reference files; you do not need them to contribute a band plan.

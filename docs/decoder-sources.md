---
kind: guide
reader: integrator
---

# Collect decoder sources for a release

This is a maintainer check, not an installation step. It does not change the image or
publish anything. If you run the image, use the source set for its exact release and
architecture. Look up the program digest or package version in `index.json`. The `inputs`
folder holds the reviewed files. Each `ubuntu` subfolder holds a source package, including
its descriptor and packaging changes. Keep the files in each subfolder together.

## Check the inventory offline

Run `just decoder-sources manifest.json` after `just setup`. This prints the package and
source counts, packaging gaps and required approvals. It returns non-zero because a plan
alone cannot authorise a release. Keep the report and raw inventory local.

Use the format 1 inventory for the exact bundle you intend to ship. The
[collector](https://github.com/m7kni/airsweeper/blob/main/tools/decoder_sources.py) pins the Ubuntu snapshot and suites. It needs
both architecture maps, with the binary version and the **source package name and source
version** for each binary. A binary rebuild suffix need not be part of the source version.
An upstream tag cannot stand in for missing distribution patches. For each candidate,
check both SHA256 values against the actual payloads. A directory needs a defined, verified
archive digest. Omitted programs must be absent, with result `left out`, a null path and
no binary hashes. Keep DSD-neo and ardopcf out.

If a source or licence is missing, stop. Obtain the exact records or leave the affected
payload and its dependent programs out, then regenerate the inventory from that bundle.
Do not just remove the records. The tool cannot inspect a binary or determine its licence.

## Stage the two architectures

Run `just setup` in a trusted checkout. Check `just --list` for `decoder-manifest`,
`decoder-trim` and `decoder-stage`. You need the matching `manifest.toml`,
`upstream.json`, `build` and `notices` under `deploy/decoder-sources`, plus the
adapter sources under `tools`. Stop if any are missing or from another release.
Run these commands from the repository root. The first plan checks local files
but cannot cover staged archives or package notices. Do not approve it.

```sh
just decoder-manifest > manifest.json
just decoder-stage manifest.json > metadata-plan.json
```

Prepare `staging` outside the public output tree. Use ordinary files, not links.

- Put the selected upstream files in `staging/upstream`, using the names in
  `upstream.json`. Do not fetch the whole catalogue. Choose only the archives for
  candidates in the plan. Check that the plan includes the separate Debian sources
  for plain Roboto Medium. Stop if the font source is absent.
- Run `just decoder-trim staging/upstream staging/trimmed` with a new output
  directory. Check that the report excludes the TETRA tables and all SatDump
  fonts, including `resources/fonts/font.ttf`. Never put the replacement font
  into the trimmed source archive.
- Use `tools/decoder_package_notices.py` with the verified offline text exports
  for both architectures and `staging` as its output. Start without `amd64` or
  `arm64` directories there. Keep the common licence appendix on each
  `staging/<architecture>/<package>/copyright` file. The tool also checks and
  stages `roboto-copyright` and `satdump-CHANGES` from the paired exports.
- Complete `staging/external` with each remaining selected `external` file in
  `notices/notice-inputs.json`. Follow `notices/external-notices.json` for the
  exact source and name. Never substitute another version.

```sh
just decoder-stage manifest.json --inputs staging > proposal.json
```

Independently review the proposal against the build and both payloads, including
**every package notice**. Their proposed hashes come from the supplied files, not
an independent source. Verify referenced licence texts and any extra notices are
covered by the notice pins. Check the two `rtl_433` binaries match the builds with
OpenSSL disabled. The collector checks inventory digests, not binary linkage.
Store the SHA256 of the exact reviewed proposal, including its final newline, in
trusted release configuration. Never calculate approval from the publishing job's
own inputs. A changed selection needs fresh review.

On the Ubuntu collection host described below, supply that digest as
`APPROVED_SHA256`. Only this step retrieves Ubuntu sources.

```sh
just decoder-stage manifest.json --inputs staging \
    --approved-sha256 "$APPROVED_SHA256" --output decoder-sources
```

If the selection differs, compare the new proposal with the reviewed one. Never
publish `staging` or either plan. Follow the output checks below.

## Prepare a separate flat approval

Use an independent review of the exact build records, permissions, binary correspondence
and dependencies for both architectures. Place only public, reviewed files together in
a clean staging directory. Fetch upstream archives separately and compare their SHA256
values with the original build pins, not just the tag. Keep every patch, wrapper, build
script and notice, including third-party terms and package copyright files. Check the
contents for local paths and private data. Files are copied verbatim, never executed or
unpacked. Do not use a current checkout in place of historical sources.

Create a separate, trusted `approval.json` in that directory. Bind it to the SHA256 of the
raw inventory bytes. Under `components` include exactly one entry per candidate plus
`bundle` for shared build files, dependency sources, package notices and any local rebuild
changes. This example shows the shape only. Replace every placeholder with a full lower-case
hex digest.

```json
{
  "manifest_sha256": "inventory digest",
  "components": {
    "bundle": {
      "ubuntu": [],
      "sources": {},
      "build": {"layout.sh": "file digest"},
      "patches": {},
      "notices": {"package-notices.tar": "file digest"}
    },
    "example": {
      "ubuntu": [],
      "sources": {"example.tar.gz": "file digest"},
      "build": {"build.sh": "file digest"},
      "patches": {"example.patch": "file digest"},
      "notices": {"COPYING": "file digest"}
    }
  }
}
```

Use plain file names, not links or paths. An empty patch map declares no separate patches.
Each program needs source files or exact Ubuntu `name=source_version` entries in `ubuntu`.
Use the latter for separately copied Ubuntu programs too, even when a library already
brings in that source. Other distributions need their complete source sets in `sources`.
Use the pool wrapper in the reviewed build checksums. Include the D-STAR header
patch for each FME variant and check that the four GPL v2 only files were removed.
The same trimmed archive and program restrictions apply to flat approvals.

## Collect and check

On a clean Ubuntu host with the project tools, APT, the Ubuntu archive keyring, CA
certificates and curl, run as an ordinary user with space for all the source packages.
For a separate flat approval only, use this command instead of `decoder-stage`:

```sh
just decoder-sources manifest.json staging/approval.json decoder-sources
```

The output directory must not exist. APT uses fresh source lists and the Ubuntu archive
signature. The historical snapshot may be past its expiry date, so only that date check is
disabled for these lists. The collector checks downloaded files against the signed index
and local files against the approval. A failure leaves no new release directory. Investigate
missing versions rather than switching to today's mirror.

Before integrating with a publisher, test the signed snapshot fetch on the release host.
Require a successful collection, verify the index against the actual image inputs and check
the staged tree for disclosure. Archive **only** the new directory beside the existing
image sources, tied to the same image digest. Do not publish a partial result, raw staging
directory, inventory or logs. This command is not wired into the publisher.

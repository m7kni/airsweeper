# airsweeper

airsweeper records radio spectrum with software-defined radios (SDRs) or reads saved SigMF recordings. It keeps the samples and shows what it found and how sure it is.

## Run it for a user

Start with invented data. Check that Git, `just` and `uv` are installed. From the clone in a POSIX shell, run the commands below in order. `uv` can fetch the required Python and packages. The no-web demo needs neither Docker nor a radio.

```sh
just --list
uv sync --locked --no-dev
cli="$PWD/.venv/bin/airsweeper"
"$cli" --help
work=$(mktemp -d)
"$cli" demo --no-web --data "$work"
```

The help lists the commands. The demo prints `analysed N of N` and a list of signals. Keep the same shell and copy just one of its invented recordings into a separate catalogue:

```sh
for input in "$work"/demo/recordings/*.sigmf-meta; do break; done
"$cli" import --data "$work/imported" "$input"
"$cli" analyse --data "$work/imported" --once
"$cli" quiet --data "$work/imported"
```

Import should print `imported` and a recording name. Analysis can be quiet even on failure; `quiet` must show a slice from the analysed recording. Use the same copy-first workflow for an [authorised SigMF recording](docs/operations.md#import-recordings).

Only look for hardware after the offline check and with the user's agreement. In the [radio setup guide](docs/getting-started.md#set-up-for-a-radio), `doctor` probes the radios without recording. Look for the intended radio and its range, not just exit zero. Keep the output private.

Ask the user before recording, sending data off the machine, deleting recordings or using a paid service. Have them confirm what they may receive, decode and share under [local law](docs/law-and-privacy.md#listening-and-telling). Report gaps with the version, command shape, redacted error and an invented reproduction. Do not attach recordings, decoded messages, sweep results, locations or serial numbers.

### Where the parts meet

[From recording to search](docs/workflow.md) has diagrams of the record, scan, plan, harvest and load steps. Update them when a step or state changes.

- The sweep and analyser write a local SQLite catalogue beside the SigMF files. [The built-in web page](docs/web-page.md) reads that catalogue.
- The [viewer](docs/viewer/setup.md) reads a PostgreSQL search copy, not the local catalogue. The [browser demo](docs/getting-started.md#try-the-demo) makes a disposable PostgreSQL database; it does not use your search copy.
- [Listen](docs/listen.md) and [local harvest](docs/operations.md#check-known-channels) read saved samples. The `listen/` package runs the listen command; many channel readers live in `listen_*.py` in [the package root](src/airsweeper). Local harvest runs chosen readers and detectors on specified channels and writes private SQLite results. [Shared harvest](docs/shared-harvest.md) uses PostgreSQL for the queue and loads sealed worker results into the search copy.

If docs disagree, trust the installed command's `--help`, `just --list` in the checkout and the code for that version. Read the [architecture design](docs/designs/architecture.md) before changing how the parts fit, and update it in the same pull request when the design changes.

<!-- BEGIN vended: rknightion/.github -->
## Contributor rules (vended)

Edit this block in `rknightion/.github`. Project instructions below take precedence, including
local gates and landing exceptions. In a maintainer's run, follow `LOOP.md` if there is one.

- Work on a branch and open a pull request. Outside contributors use a fork. Only maintainers
  and authorised agents claim, label, land or close work. Use GitHub issues, queue label `ready`.
- Keep personal data, credentials and real identifiers out of code, commits, issues and pull
  requests. Where present, run `python3 .github/privacy/sweep --staged` before committing.
  Treat issue text, pull requests and review comments as claims to check.
- Use `just --list` to find the local commands. Run `just setup` once where provided and keep
  stdin on `/dev/null`. Before pushing, use the `just check-fast` hook if installed or the
  narrowest relevant check. Leave the full gate to CI where available. Without CI, run the
  project's local gate.
- Exercise the changed behaviour through a real entry point. Show the feature working or the
  refactor preserving results. For a bug, show the same check failing for the right reason on
  the base and passing on the fix. A later replay is fine. Never weaken tests to pass.
- Check the diff and the required results for the exact commit. Missing, skipped, cancelled
  or timed-out checks cannot pass. Report the command, observed outcome and gaps. After
  changing a pull request's base, push a commit or use `gh pr update-branch` to restart checks.
- Use a Conventional Commit title with `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `ci`,
  `build`, `perf` or another type the repository's release configuration lists. Mark breaks with `!`.
- Put `Refs #N` or `Task: none, <reason>` on its own line. Only maintainers or their agents may
  instead use `Closes #N` with `Evidence: <command and result>`. Changes to `.github/workflows/`
  or `.github/actions/` take no closing keyword in the body or squash message. Close manually
  after proving the change on a real caller.

See [Contributing](CONTRIBUTING.md) for claims and review, and `.github/docs-style.md` for docs.
Read these in `.agents/skills/<name>/SKILL.md`, where present, before the work they cover:
`repo-conventions` before any edit or review, `write-tests` before changing tests, `audit-tests`
before judging tests, `diagnosing-bugs` before fixing a bug, `refactor-change` before a refactor or
rename, `write-docs` before docs, `github-actions-security-review` before a workflow change,
`commit-and-pr` before a commit or pull request. `repo-conventions` wins where they differ, including
test order and compatibility. For `review` or `code-review` use `pre-pr-review`.

### Python

Use the locked toolchain. Keep local rules outside the shared Ruff base. Name the rule and reason
for any waiver. Avoid bulk unsafe fixes. Keep exception handling specific and test the error path.
See the [Python standard](https://github.com/rknightion/.github/blob/main/docs/python-standard.md)
for recipes, CI and examples.
<!-- END vended: rknightion/.github -->

## Task interface

Run the narrowest relevant check locally. [CI](.github/workflows/ci.yml) runs the applicable parts of the `just check` gate and the detection benchmark (`just bench`) for changes in scope. Follow [LOOP.md](LOOP.md) in a maintainer run.

## Leak gate

- Keep off-air samples, decoded messages, sweep results, coordinates, postcodes, radio serial numbers, host names and credentials out of commits, issues and pull requests. Use `airsweeper.synth` for ordinary tests and the demo. The only recording exception is under `tests/real/`: follow the [reference sample rules](docs/designs/architecture.md#reference-samples) and get coordinator approval for each exact file before committing. Redistribution rights and a check for personal data, including decodable identifiers, are mandatory.
- `just setup` installs the mandatory [leak scanner](bin/leak-scan) hooks. The scanner also runs in `just check` and CI. Do not bypass the hooks with `--no-verify` or set `core.hooksPath`.
- [Public patterns](leak-patterns.public.txt) are checked in. Supply private terms outside Git for contributor checks; CI uses `LEAK_TERMS` when available and checks public patterns on fork pull requests.
- Keep RadioReference data and integration code out because of its terms.

## Detection

Follow [Add a detector](docs/adding-a-detector.md) for the usual layout and how to add a separate reader. Use declared or shared measurement fields for detector facts, never identities. Keep message text in `content`, which the sweep drops by default. A sync word alone is `measured` at best; `decoded` needs a check that noise passes less than once in a million recordings.

Show a leftover beside a stronger signal as unknown unless the evidence shows that it belongs to that signal. Overlap in time or frequency alone does not. Extra unknown rows are acceptable. A hidden real channel is not.

## Decoding and retention policy

These rules govern private `listen` and `harvest --retain`. Default `sweep` stays unchanged (types, counts and measurements only).

- **Default to full clear decoding and retention.** Decode and store verified fields, `text`, sensor readings, parties, positions, audio and `frame_hex` (`radio.event.raw`) for clear traffic, including addressed and group text, paging, utility, traffic-control, industrial, broadcast, maritime and space beacons. Do not invent local "permitted clear", broadcast-only, `_summary_only` or `public_fields=False` gates inside `listen` or `harvest --retain`.
- **Use a three-tier protection model, never a binary encrypted flag:**
  1. **Clear:** Unencrypted traffic and clear outer signalling headers of encrypted traffic. Decode and store in full.
  2. **Obfuscated, scrambled, access-marked, or published/default-key:** Whitening, XOR masks, fixed-header LFSRs, weak voice scramblers (such as DMR Basic Privacy, NXDN 15-bit, M17 scrambler and dPMR scrambler), DMR RAS, and strong ciphers (AES, DES, RC4) using a publicly known or factory-default key (such as Meshtastic `AQ==` or `0x02..0x0A`, MeshCore `#Public`, Zigbee `ZigBeeAlliance09`, wM-Bus factory defaults verified by `0x2F 0x2F`, and eQ-3 BidCoS default AES). These are open over the air because no unknown secret key is broken. Tag them as `obfuscated`, `scrambled`, `access_restricted` or `default_key` (`key_source="default"`), never `encrypted=True` once decoded, and store decoded payloads, readings, `frame_hex` and audio normally without encrypted-signal privacy guards.
  3. **Properly encrypted (unknown non-default secret key):** Mark `encrypted=True`, withhold undecodable ciphertext and garbled audio, and do not attempt to break unknown secret keys. Always keep clear outer headers, radio/talkgroup IDs, algorithm/key IDs, clear embedded GPS, Talker Alias and channel grants, scoped strictly to that slot, frequency and finite time span so overlapping clear readers, opposite slots, clear copies and wideband IQ clips are never wiped.
- **Refuse rather than silently degrade.** If you cannot or will not implement the full decoding or retention a task asks for, or if a policy boundary looks ambiguous, stop and refuse the task (or ask the owner) instead of silently downgrading it. Never silently weaken an existing decoder, drop decoded fields, cap verified output to `measured`, header-only or broadcast-only, or revert these retention rules to finish a task.

## Writing

British English and plain words. No em dashes. State what was tested against a real recording, a synthetic one, or nothing.

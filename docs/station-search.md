---
description: Find checked LTE and 5G NR cells in a saved recording, and tell when the capture has enough bandwidth for system information.
kind: guide
reader: user
---

# Find LTE and 5G NR cells in a recording

Search a saved tuning for public cellular broadcast information. These commands do not open a radio or read subscriber traffic.

## Run a search

Use a SigMF recording with at least 40 ms of samples. Its metadata supplies the sample rate and centre frequency. Pick the command for the signal you expect:

```sh
airsweeper listen station lte-search capture.sigmf-meta
airsweeper listen station nr-search capture.sigmf-meta
```

For a raw file, use `--rate-hz` and `--centre-hz` to give the capture settings. The default raw format is little-endian complex int16. Use `--datatype cf32_le` for little-endian complex float32. Use the command's `--help` for the input options.

## Read the result

Each JSON line names a cell whose broadcast channel passed its CRC. No checked cell means no JSON and a non-zero exit. For LTE, `frequency_hz` is the carrier frequency. For NR, it is the synchronisation block frequency, which can differ from the carrier centre.

Checked system information block 1 (SIB1) adds the advertised network codes, tracking area and cell identity when present. Otherwise a `sib1` field explains what was missing or unsupported. A CRC checks the received bits, not the transmitter's identity.

| Search | Supported SIB1 path | What the recording needs |
| --- | --- | --- |
| LTE | Normal-prefix FDD or TDD, with a localised format 1A grant. | The whole occupied LTE channel, not just its central broadcast channel. |
| NR | FR1 Case A at 15 kHz or Case C at 30 kHz, with matching control spacing. Type0 pattern 1, default time allocations and QPSK, with localised or interleaved resource blocks. | The synchronisation block and the scheduled allocation. Missing control resources count as erasures. Separate copies are not combined. |

If the capture is too narrow, the command can still report a checked master information block. Search a wider saved tuning for SIB1 rather than cutting down the original. In harvest, a narrow channel hint selects which cells to report. It does not crop the usable spectrum before reading the broadcast.

These paths were checked on invented recordings. The LTE TDD and expanded NR cases have not been checked on live signals here.

"""Sweeps radio spectrum, records it, works out what every signal is and shows it on a web page."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from textwrap import fill
from typing import TYPE_CHECKING

from airsweeper import __version__, diagnostics, dmr_keyring, packs
from airsweeper.config import ConfigError, PassPlan, check_sdrplay_plan, load
from airsweeper.listen_devices import DEVICES, FAMILIES
from airsweeper.listen_readers import NARROW_MODES, OFFLINE_PICTURE_READERS
from airsweeper.storage import GB, Folder

if TYPE_CHECKING:
    from airsweeper.sources.lock import Planned

OK, FAILED, USAGE = 0, 1, 2
UNRECORDED = "no recording matches"

# Keep discovery independent of the DSP imports. A parity test checks the reader registries.
_LISTEN_MODE_GROUPS = {
    "automatic": ("auto",),
    "analogue voice": (
        "am",
        "airband-am",
        "military-am",
        "nfm",
        "marine-fm",
        "amateur-fm",
        "repeater-fm",
        "business-fm",
        "short-fm",
        "broadcast-fm",
        "usb",
        "lsb",
    ),
    "digital voice": (
        "dmr",
        "dpmr",
        "nxdn48",
        "nxdn96",
        "p25-1",
        "p25-2",
        "ysf",
        "dstar",
        "m17",
        "x2-tdma",
        "fusion",
        "p25",
        "p25p2",
        "x2",
    ),
    "packet and signalling": (
        "aprs",
        "rds",
        "dmr-data",
        "dcs",
        *(mode for mode in NARROW_MODES if mode not in DEVICES),
        "mpt",
        "telemetry-4fsk",
        "p25-data",
        "smartnet",
        "edacs",
        "dpmr-data",
        "fusion-data",
        "tetra-bsch",
        "dstar-data",
        "m17-data",
        "nxdn-data",
    ),
    **FAMILIES,
    "offline pictures": tuple(OFFLINE_PICTURE_READERS),
    "offline decoders": (
        "ft4-lib",
        "ft8-lib",
        "freedv-rade",
        "rds2",
        "meshcore-soft",
        "acars-apps",
        "dab-cli",
        "imet4",
        "imet54",
        "lms6",
        "meisei",
        "iridium-sniffer",
        "inmarsat-sniffer",
    ),
    # Keep parsing other commands independent of the offline decoder stack.
    "offline aviation": ("dumpvdl2", "dumphfdl", "acarsdec", "readsb"),
}


class Failure(Exception):
    """Something the user can act on. Printed without a traceback."""


def _mhz(text: str) -> int:
    """A frequency in MHz, as Hz."""
    return round(float(text) * 1e6)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="airsweeper", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--data", type=Path, help="data folder (default: ./airsweeper-data)")
    shared.add_argument(
        "--config", type=Path, help="settings file (default: config.toml in the data folder)"
    )
    shared.add_argument("--country", help="country pack, such as uk")
    shared.add_argument("--bandplan", type=Path, metavar="FILE", help="use a local band plan")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, does: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=does, description=does, parents=[shared])

    def limits(command: argparse.ArgumentParser, needed: bool = False) -> None:
        command.add_argument("--low", type=_mhz, default=0, required=needed, metavar="MHZ")
        command.add_argument("--high", type=_mhz, default=0, required=needed, metavar="MHZ")

    for name, does in (
        ("plan", "show how long a sweep takes and what it needs, without recording"),
        ("run", "record, analyse and serve the page"),
        ("record", "only record"),
    ):
        command = add(name, does)
        command.add_argument("--pass", dest="passes", action="append", metavar="NAME")
        if name == "record":
            command.add_argument("--radio", metavar="LABEL")
        if name != "plan":
            command.add_argument(
                "--at", metavar="ISO_TIME", help="wait until then, and warn live users in good time"
            )
    command = add(
        "listen",
        "export authorised digital voice, identifiers and checked positions from recordings",
    )
    command.formatter_class = argparse.RawDescriptionHelpFormatter
    command.epilog = """Listen subcommands:
  conversations  browse or regroup recorded calls
  enhance        make a cleaner copy of analogue audio
  transcribe     transcribe saved calls
  speakers       label grouped calls in the private search database
  sync           sync a private database to a search copy
  embed          index transcripts for semantic search
  import         import listen reports into a private database
  query          export results from a private database
  modes          list accepted modes by family
  packet         test a local TOML rule on one centred SigMF clip
  station        check one DAB, GSM, LTE or NR broadcast block offline"""
    command.add_argument("frequencies", nargs="+", type=_mhz, metavar="MHZ")
    command.add_argument(
        "--in", dest="inputs", action="append", type=Path, default=[], metavar="FILE_OR_FOLDER"
    )
    command.add_argument("--out", type=Path, default=Path("calls"))
    command.add_argument(
        "--decoder-pool", type=Path, metavar="PATH", help="use a persistent Linux DSD-FME launcher"
    )
    command.add_argument(
        "--database", type=Path, help="use private SQLite output instead of loose reports"
    )
    command.add_argument(
        "--save-data",
        action="store_true",
        help="save private data, including checked messages, positions and pictures",
    )
    command.add_argument(
        "--mode",
        default="auto",
        choices=tuple(mode for modes in _LISTEN_MODE_GROUPS.values() for mode in modes),
        metavar="MODE",
        help="decoder mode (default: auto); list modes with airsweeper listen modes",
    )
    command.add_argument("--format", choices=("mp3", "aac"), default="mp3")
    command.add_argument("--from", dest="after", metavar="ISO_TIME")
    command.add_argument("--to", dest="before", metavar="ISO_TIME")
    command = commands.add_parser("listening", help="work with blind listening tests")
    command.add_subparsers(required=True).add_parser(
        "export", help="export verified words and local audio for benchmarking"
    )
    command = add("analyse", "only analyse")
    command.epilog = "Use airsweeper analyse packet RULE CLIP to test a local TOML rule offline."
    command.add_argument("--once", action="store_true", help="stop when nothing is left to do")
    commands.add_parser("archive", help="export complete months of control frames and bursts")
    integrations = commands.add_parser("integrations", help="run an opt-in integration")
    integrations.add_subparsers(required=True).add_parser(
        "sondehub", help="preview or send checked weather balloon telemetry to a local receiver"
    )
    commands.add_parser("cluster", help="run and control a shared harvest across machines")
    commands.add_parser("cluster-plan", help="plan a shared harvest from recordings or a catalogue")
    commands.add_parser("cluster-check", help="check a shared harvest node before seeding")
    command = add(
        "harvest", "check specified channels in SigMF recordings, resuming incomplete work"
    )
    command.add_argument("paths", nargs="+", type=Path, metavar="PATH")
    command.add_argument("--channel", action="append", required=True, metavar="HZ:WIDTH:DETECTOR")
    command.add_argument("--jobs", type=int, default=1, help="parallel recordings")
    command.add_argument(
        "--checkpoint",
        action="store_true",
        help="save completed decoder batches in private staging until commit",
    )
    command.add_argument(
        "--worker-timeout",
        type=int,
        metavar="SECONDS",
        help="time limit per recording (default 3600 seconds)",
    )
    command.add_argument(
        "--retain",
        action="store_true",
        help="keep checked content, audio and the replay index privately",
    )
    command.add_argument(
        "--from-cache", action="store_true", help="apply new readers to saved active cuts only"
    )
    command.add_argument(
        "--cache-type",
        action="append",
        default=[],
        help="also cache IQ for this reader or protocol",
    )
    command.add_argument(
        "--cache-mb", type=int, default=0, help="total IQ cache limit in decimal MB"
    )
    command.add_argument("--gate", action="store_true", help="skip quiet windows")
    command.add_argument(
        "--audit", type=int, default=2, help="percentage of quiet channel minutes to test"
    )
    command.add_argument("--repeat", action="store_true", help="repeat completed checks")
    command = add("backfill", "preview or apply a new reader to selected private intervals")
    command.add_argument(
        "--jobs",
        type=int,
        choices=range(1, 65),
        metavar="N",
        default=1,
        help="parallel recordings (1 to 64, default: 1)",
    )
    command.add_argument(
        "--read-from", choices=["auto", "cache", "original", "slice"], default="auto"
    )
    command.add_argument("--slices", type=Path, help="root of full-length SigMF slices")
    command.add_argument("--reader", required=True, help="new channel reader")
    command.add_argument("--source", choices=["sqlite", "postgresql"], default="sqlite")
    command.add_argument("--dsn-file", type=Path, help="private PostgreSQL settings file")
    command.add_argument("--decoder", help="name of previous reader")
    command.add_argument("--version", help="previous reader build")
    command.add_argument("--protocol")
    command.add_argument("--kind", choices=["signal", "message", "frame", "call"])
    command.add_argument("--group")
    command.add_argument("--frequency-hz", type=int)
    command.add_argument("--from", dest="after")
    command.add_argument("--to", dest="before")
    command.add_argument("--speed", type=float, help="input seconds processed per second")
    command.add_argument(
        "--apply", action="store_true", help="save private results, otherwise estimate only"
    )
    command.add_argument(
        "--replace-keyring-results",
        action="store_true",
        help="replay although the DMR keyring here is not the one that made stored results",
    )
    add("web", "only serve the page")
    command = add(
        "viewer", "serve the viewer of a search database, which needs no data folder or radio"
    )
    command.formatter_class = argparse.RawDescriptionHelpFormatter
    command.epilog = """Publish to the viewer (use COMMAND --help for arguments):
  import-sweep      save a survey and its spectrum
  import-catalogue  publish a named personal collection
  import-artemis    index an offline reference folder
  build-clips       prepare a clip set for the viewer worker
  bulk-clips        prepare unknown signal clips within a byte budget

Maintain the viewer (use COMMAND --help for arguments):
  backfill-unknown-shapes  fill missing measured shapes on existing Unknown rows"""
    command.add_argument(
        "action",
        nargs="?",
        choices=(
            "migrate",
            "maintain",
            "backup",
            "restore",
            "import-suggestions",
            "waveforms",
            "mqtt",
            "cot",
            "satnogs",
            "sondehub",
        ),
        help="look after viewer tables or run an optional local integration",
    )
    command.add_argument(
        "path",
        nargs="?",
        type=Path,
        help="maintenance DSN file, backup folder, private suggestions, CoT input export or offline reference JSON",
    )
    add("live", "lend radios to the viewer, until a planned recording needs them")
    command = add("agent", "run a local tuner pool with invented or configured radios")
    choice = command.add_mutually_exclusive_group(required=True)
    choice.add_argument("--synthetic", action="store_true")
    choice.add_argument("--configured", action="store_true")
    command.add_argument("--radio", metavar="LABEL")
    command.add_argument(
        "--control-dsn-file",
        type=Path,
        help="follow viewer assignments on a synthetic radio or configured Airspy (antenna power off)",
    )
    command.add_argument("--slot", type=int, help="positive control slot for this agent")
    command.add_argument("--spool", type=Path, help="private outbox for synthetic pinned calls")
    command.add_argument("--discover", action="store_true", help="probe configured radios once")
    command.add_argument("--centre-hz", type=int, default=100_000_000)
    command.add_argument("--carrier-hz", type=int, default=100_001_000)
    command.add_argument("--rate-hz", type=int)
    command.add_argument("--gain", type=float)
    command.add_argument("--pre-trigger-s", type=float)
    command.add_argument("--history-bytes", type=int)
    command.add_argument("--pinned", type=int, nargs=3, metavar=("A_HZ", "B_HZ", "RECORD_HZ"))
    command.add_argument("--roving", type=Path, metavar="WATCHLIST")
    command.add_argument("--chunks", type=int, default=32, help="input chunks for a pinned run")
    command.add_argument(
        "--packed-real", action="store_true", help="invent a double-rate real ADC for --pinned"
    )
    command = add("demo", "try it with invented signals and no radio")
    command.add_argument("--seconds", type=float, default=6.0, help="length of each recording")
    command.add_argument("--port", type=int, default=8080, help="demo viewer port")
    command.add_argument("--no-web", action="store_true", help="stop after the analysis")
    command.add_argument(
        "--check", action="store_true", help="fail when a signal of the demo was not named"
    )
    command = add("import", "copy SigMF recordings into the data folder")
    command.add_argument("paths", nargs="+", type=Path, metavar="PATH")
    command.add_argument("--move", action="store_true", help="move them instead")
    command = add("reanalyse", "analyse recordings again")
    command.add_argument(
        "--names", action="store_true", help="only name again, from stored evidence"
    )
    command.add_argument("--type", default="", help="only recordings where this type was heard")
    command.add_argument("--since", default="", metavar="DATE")
    limits(command)
    command = add(
        "quiet", "say what each slice holds, and how strong a signal could be missed there"
    )
    limits(command)
    command = add("cut", "write a piece of spectrum from every recording that covers it")
    limits(command, needed=True)
    command.add_argument("--out", type=Path, required=True)
    command.add_argument("--start", type=float, default=0.0, metavar="SECONDS")
    command.add_argument("--seconds", type=float)
    command = add("join", "write recordings that follow each other without a break as one file")
    command.add_argument("paths", nargs="+", type=Path, metavar="FILE_OR_FOLDER")
    command.add_argument("--out", type=Path, required=True, metavar="FOLDER")
    command = add(
        "export",
        "write a SigMF pair, .sigmf tar, .sigmf-collection, .analysis.json companion or bitshuffled .iqz copy",
    )
    command.add_argument("recording")
    command.add_argument(
        "--clips",
        action="store_true",
        help="save signal windows as a collection and keep the original",
    )
    command.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="RECORDING",
        help="another recording for a collection",
    )
    command.add_argument("--out", type=Path, required=True)
    command = add("retain", "manage derived wideband copies only, never original recordings")
    command.add_argument(
        "--cache", metavar="RECORDING", help="make a managed IQZ copy instead of checking limits"
    )
    action = command.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="show proposed changes only")
    action.add_argument("--apply", action="store_true", help="apply the enabled retention policy")
    command = add("remove", "delete samples and keep their results")
    command.add_argument("--before", default="", metavar="DATE")
    command.add_argument("--yes", action="store_true", help="do it without asking")
    limits(command)
    command = add("detectors", "list every signal type and how well it is recognised")
    command.add_argument("--markdown", action="store_true")
    command = add("bench", "measure the detectors against generated signals")
    command.add_argument("--profile", choices=("ci", "full", "local", "impairments"), default="ci")
    command.add_argument("--family", action="append")
    command.add_argument("--type", dest="types", action="append")
    command.add_argument("--background", type=Path)
    command.add_argument("--update-quality", action="store_true")
    command.add_argument("--jobs", type=int, default=0, help="processes (default: one a core)")
    command.add_argument("--trials", type=int, default=0, help="for each type and strength")
    command.add_argument("--shard", default="1/1", help="which part of the types, as in 2/4")
    command.add_argument("--out", type=Path)
    add("check-bandplan", "check the selected band plan and list its frequency ranges")
    add("fetch-register", "get the current UK licence register from Ofcom")
    add("doctor", "check radios, programs and the disk")
    command = add("record-duo", "record two RSPduo tuners into paired SigMF folders")
    command.add_argument("--pass", dest="passes", action="append", required=True, metavar="NAME")
    command.add_argument("--out", type=Path, required=True, help="folder for importable pairs")
    command.add_argument(
        "--fixed-hz", type=int, help="hold tuner 2 here instead of sharing the sweep"
    )
    command.add_argument(
        "--control-dir", type=Path, help="private RSPduo control directory shared with the viewer"
    )
    command.add_argument(
        "--single-config", type=Path, help="two one-tuner profiles for viewer control"
    )
    command = commands.add_parser("decoder-programs", help="list or install decoder programs")
    command.add_argument("--json", action="store_true", help="write the inventory as JSON")
    modes = command.add_subparsers(dest="mode")
    listing = modes.add_parser("list", help="list excluded and locally added programs")
    listing.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    fetch = modes.add_parser("fetch", help="install pinned publisher releases into /decoders")
    fetch.add_argument("program", help="one program name or all")
    fetch.add_argument("--input", type=Path, help="local pinned .run file for fetch sdrplay only")
    fetch.add_argument("--accept-terms", action="store_true", help="agree without prompting")
    command = commands.add_parser("_job", parents=[shared])
    command.add_argument("kind", choices=("prepare", "examine"))
    command.add_argument("name")
    command.add_argument("--recording", type=int, required=True)
    command.add_argument("--limit", type=float, required=True)
    command.add_argument("--off", action="append", default=[])
    command.add_argument("--serial", action="store_true")
    return parser


class App:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        chosen = args.data or os.environ.get("AIRSWEEPER_DATA") or "airsweeper-data"
        self.folder = Folder(Path(chosen).resolve())
        self.config_path: Path = args.config or self.folder.config
        if args.config and not args.config.exists():
            raise ConfigError(f"{args.config} does not exist")
        config = load(self.config_path)
        if config.dmr.keyring_file:
            # Harvest workers and child processes find the file by its path.
            os.environ[dmr_keyring.VARIABLE] = str(Path(config.dmr.keyring_file).expanduser())
        self.config = replace(config, country=args.country) if args.country else config
        if args.bandplan is not None:
            self.config = replace(self.config, bandplan=str(args.bandplan.absolute()))
        self.bandplan = packs.bandplan(
            self.config.country, self.config.bandplan_file(self.folder.root)
        )

    def shared(self) -> list[str]:
        """The options that a child process needs to see the same settings."""
        out = ["--data", str(self.folder.root), "--country", self.config.country]
        if self.args.config:
            out += ["--config", str(self.args.config)]
        if path := self.config.bandplan_file(self.folder.root):
            out += ["--bandplan", str(path)]
        return out

    def catalogue(self):
        from airsweeper.catalogue import Catalogue

        self.folder.make()
        return Catalogue(self.folder.catalogue)

    def passes(self) -> list[PassPlan]:
        names = getattr(self.args, "passes", None)
        if not names:
            return list(self.config.passes)
        known = {plan.name: plan for plan in self.config.passes}
        missing = [name for name in names if name not in known]
        if missing:
            raise ConfigError(f"no pass called {', '.join(missing)}; there is: {', '.join(known)}")
        return [known[name] for name in names]

    def everyone(self, plans: dict[str, Planned] | None = None, *, recording: str | None = None):
        """Every radio with what it can do."""
        from airsweeper.sources import SourceError, describe, radios, shared

        found = shared()
        configured = [radio for radio, _ in found] if found else radios(self.config)
        # The environment shares capabilities, not permission to energise a socket.
        if found and any(r.bias_t for r in (*configured, *self.config.radios)):
            if tuple(configured) != self.config.radios:
                raise ConfigError("antenna power requires matching local radio settings")
            found = list(zip(self.config.radios, (info for _, info in found), strict=True))
        # Discovery and supervisor hand-offs can supply radios absent at config load.
        for radio in configured:
            check_sdrplay_plan(radio, self.config.passes)
        if found:
            return found
        # Concurrent record commands must each publish their own radio before asking the other.
        # Restore configuration order below because it decides which radio gets each slice.
        capabilities = {}
        for radio in sorted(configured, key=lambda item: item.label != recording):
            try:
                plan = plans.get(radio.label) if plans else None
                info = describe(
                    radio,
                    inherited=plan.guards if plan else (),
                    other=recording is not None and radio.label != recording,
                )
                if plan:
                    plan.publish(info)
                capabilities[radio.label] = info
            except SourceError as error:
                raise Failure(f"{radio.label}: {error}") from error
        if not configured:
            raise Failure("no radio found. Is it plugged in? Try: airsweeper doctor")
        return [(radio, capabilities[radio.label]) for radio in configured]

    # commands

    def plan(self) -> int:
        self._say_plan(self.everyone())
        return OK

    def _say_plan(self, everyone) -> None:
        from airsweeper.plan import needs, slices

        passes = self.passes()
        try:
            total = needs(passes, everyone, self.config.storage.lossless)
        except ValueError as error:
            raise ConfigError(str(error)) from error
        if not total.slices:
            raise ConfigError("no radio reaches any part of the planned ranges")
        swept = []
        for plan in passes:
            planned = slices(plan, everyone, warn=print)
            print(
                f"pass {plan.name}: {len(planned)} slices of {plan.seconds:g} s, {plan.visits} visit(s)"
            )
            if self.config.bandplan:
                swept.extend(
                    (s.centre_hz - s.usable_hz // 2, s.centre_hz + s.usable_hz // 2)
                    for s in planned
                )
        free = self.folder.free() if self.folder.root.exists() else _free_near(self.folder.root)
        print(f"recordings:  {total.recordings}")
        print(f"time:        {_hours(total.hours)}")
        print(f"disk:        {_size(total.low_bytes)} to {_size(total.high_bytes)} when finished")
        print(
            f"             {_size(total.waiting_bytes)} more while recordings wait for compression"
        )
        print(
            f"free now:    {_size(free)}, of which {self.config.storage.reserve_gb:g} GB is kept free"
        )
        print(f"memory:      about {total.memory_mb / 1000:.1f} GB while analysing")
        room = free - self.config.storage.reserve_gb * GB
        if total.waiting_bytes > room:
            raise Failure("the disk cannot hold even the first recordings above the reserve")
        if total.low_bytes + total.waiting_bytes > room:
            print(
                "warning:     the whole plan does not fit; recording will pause when the disk is full"
            )
        self._say_country()
        if self.config.bandplan:
            covered = [
                band
                for band in self.bandplan.bands
                if any(low < band.high_hz and band.low_hz < high for low, high in swept)
            ]
            print(f"bands in sweep: {len(covered)}")
            self._say_bands(covered)

    def check_bandplan(self) -> int:
        path = self.config.bandplan_file(self.folder.root)
        count = len(self.bandplan.bands)
        print(f"{path or self.bandplan.country}: {count} {'band' if count == 1 else 'bands'}")
        self._say_bands(self.bandplan.bands)
        return OK

    @staticmethod
    def _say_bands(bands: Sequence[packs.Band]) -> None:
        for band in bands:
            print(f"  {band.low_hz} to {band.high_hz} Hz: {band.name}")

    def _say_country(self) -> None:
        if self.config.country == "generic" and not self.config.bandplan:
            others = ", ".join(name for name in packs.available() if name != "generic")
            if others:
                print(
                    f'country:     none chosen. Add --country NAME, or country = "NAME" in config.toml. There is: {others}'
                )

    @contextmanager
    def _wait(self, label: str | None = None) -> Generator[dict[str, Planned]]:
        """Keep the selected radio from discovery onwards, unless a supervisor did discovery."""
        from airsweeper.sources import lock, radios, shared

        if (
            sum(
                r.driver == "sdrplay" and r.device_args.get("mode") == "DT"
                for r in self.config.radios
            )
            > 1
        ):
            raise ConfigError("use record-duo to share one RSPduo between two tuners")
        if not self.args.at and (label is None or shared()):
            yield {}
            return
        from airsweeper.listen.recordings import utc

        try:
            at = utc(self.args.at).timestamp() if self.args.at else 0.0
        except ValueError as error:
            raise ConfigError(f"--at: {error}") from error
        selected = [r for r in radios(self.config) if label in (None, r.label)]
        try:
            with lock.wait(selected, at) as plans:
                yield plans
        except lock.Refused as error:
            raise Failure(str(error)) from error

    def run(self) -> int:
        with self._wait() as plans:
            return self._run(plans)

    def _run(self, plans: dict[str, Planned]) -> int:
        from airsweeper.sources import share
        from airsweeper.supervise import Supervisor

        everyone = self.everyone(plans)
        share(everyone)
        self._say_plan(everyone)
        self.folder.make()
        keeper = Supervisor()
        for radio, _ in everyone:
            extra = [part for name in self.args.passes or () for part in ("--pass", name)]
            keeper.add(
                f"record {radio.label}",
                "record",
                "--radio",
                radio.label,
                *extra,
                *self.shared(),
                plan=plans.get(radio.label),
            )
        keeper.add("analyse", "analyse", *self.shared())
        keeper.add("page", "web", *self.shared())
        return keeper.run()

    def record(self) -> int:
        with self._wait(self.args.radio) as plans:
            return self._record(plans)

    def _record(self, plans: dict[str, Planned]) -> int:
        from airsweeper.record import Recorder
        from airsweeper.sources import Locked, SourceError, lock, open_source

        everyone = self.everyone(plans, recording=self.args.radio)
        labels = [radio.label for radio, _ in everyone]
        wanted = self.args.radio or (labels[0] if len(labels) == 1 else "")
        if wanted not in labels:
            raise ConfigError(f"choose a radio with --radio: {', '.join(labels)}")
        radio = next(radio for radio, _ in everyone if radio.label == wanted)
        plan = plans.get(wanted)
        inherited = plan.guards if plan else lock.inherited_guards()
        try:
            opened = open_source(radio, inherited=inherited) if inherited else open_source(radio)
            with closing(opened) as source:
                recorder = Recorder(self.folder, self.config, radio, everyone, source)
                if not plan and isinstance(source, Locked):
                    source.held.publish(recorder.info)
                recorder.run(self.passes())
        except SourceError as error:
            raise Failure(f"{radio.label}: {error}") from error
        return OK

    def listen(self) -> int:
        import sqlite3
        import wave
        from compression import zstd

        from airsweeper.listen import listen
        from airsweeper.listen.pool import decoder_pool
        from airsweeper.listen.recordings import utc

        args = self.args
        try:
            dmr_keyring.load()  # say what is wrong with the file before reading a recording
            with decoder_pool(args.decoder_pool) as decoder:
                saved, skipped, positions, failed = listen(
                    self.folder,
                    args.inputs,
                    args.out,
                    args.frequencies,
                    args.mode,
                    args.format,
                    utc(args.after) if args.after else None,
                    utc(args.before) if args.before else None,
                    decoder=decoder,
                    database=args.database,
                    save_data=args.save_data,
                    content=self.config.content if args.mode == "rds" else None,
                )
        except (OSError, ValueError, sqlite3.Error, wave.Error, zstd.ZstdError, EOFError) as error:
            raise Failure(str(error)) from error
        print(
            f"{saved} calls saved, {skipped} encrypted calls skipped, {positions} checked positions"
        )
        if failed:
            error = Failure(f"{failed} failed stretches, rerun to retry them")
            if active := diagnostics.current():
                active.child_error = error
            raise error
        return OK

    def analyse(self) -> int:
        from airsweeper.analyse import Analyser, Busy

        try:
            analyser = Analyser(self.folder, self.config, config_path=self.args.config)
        except Busy as error:
            raise Failure(str(error)) from error
        for name in analyser.damaged:
            diagnostics.log("skip", "DamagedInput")
            print(f"left alone, it is damaged or incomplete: {name}", file=sys.stderr)
        try:
            analyser.run(once=self.args.once)
        finally:
            analyser.close()
        return OK

    def backfill(self) -> int:
        import sqlite3

        from airsweeper.harvest.backfill import run
        from airsweeper.harvest.store import KeyringMismatch

        try:
            return OK if run(self.folder.root, self.args) else FAILED
        except (KeyringMismatch, dmr_keyring.KeyringError) as exc:
            raise Failure(str(exc)) from exc
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise Failure(f"backfill failed ({type(exc).__name__})") from exc

    def harvest(self) -> int:
        from airsweeper.harvest import run

        args = self.args
        try:
            ok = run(
                self.folder.root,
                args.paths,
                args.channel,
                args.jobs,
                args.audit,
                args.gate,
                args.repeat,
                args.retain,
                args.from_cache,
                tuple(args.cache_type),
                args.cache_mb * 1_000_000,
                worker_timeout=args.worker_timeout,
                checkpoint=args.checkpoint,
            )
        except BlockingIOError as exc:
            raise Failure("a harvest is already running") from exc
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        return OK if ok else FAILED

    def web(self) -> int:
        from airsweeper.web import serve

        self.catalogue().close()
        serve(self.folder, self.config)
        return OK

    def viewer(self) -> int:
        from airsweeper import listen_service_metrics

        try:
            from airsweeper.viewer import maintain, migrate, serve, settings
        except ModuleNotFoundError as error:
            raise Failure(f"the viewer needs the search extra: {error.name} is missing") from error

        if self.args.action:
            try:
                if self.args.action == "maintain":
                    print(maintain.command(self.args.path))
                    return OK
                if self.args.action == "cot":
                    from airsweeper.viewer.cot import send_export

                    print(f"Sent {send_export(self.config.viewer, self.args.path)} position events")
                    return OK
                # Local maintenance opens no HTTP listener. Validate as serve() does.
                found = settings.resolve(
                    self.config.viewer, self.config_path.parent, auth_supported=True
                )
                if self.args.action in ("satnogs", "sondehub"):
                    from airsweeper.viewer.references import mirror

                    print(mirror(found, self.args.action, self.args.path))
                    return OK
                if self.args.action == "mqtt":
                    from airsweeper.viewer.mqtt_export import snapshot

                    snapshot(found, self.config.viewer)
                    return OK
                print(migrate.command(found, self.args.action, self.args.path))
            except ConfigError:
                raise
            except (OSError, ValueError) as error:
                raise Failure(str(error)) from error
            return OK
        with listen_service_metrics.command():
            serve(self.config.viewer, self.config_path.parent)
        return OK

    def agent(self) -> int:
        from airsweeper.agent import run
        from airsweeper.sources import SourceError

        try:
            run(self.args, self.folder.recordings, self.config.radios)
        except (ValueError, OSError, SourceError) as error:
            raise Failure(str(error)) from error
        return OK

    def live(self) -> int:
        from airsweeper.live import serve

        serve(self.folder, self.config)
        return OK

    def demo(self) -> int:
        from airsweeper.demo import run

        return run(
            self.folder.root / "demo",
            self.args.seconds,
            not self.args.no_web,
            self.config.country if self.config.bandplan else self.args.country,
            self.args.check,
            bandplan=self.config.bandplan_file(self.folder.root),
            port=self.args.port,
        )

    def fetch_register(self) -> int:
        from airsweeper.reference import RegisterError, fetch

        print("fetching the register from Ofcom, about 55 MB", flush=True)
        try:
            rows, dated = fetch(self.folder.root / "reference")
        except RegisterError as error:
            raise Failure(str(error)) from error
        print(f"kept {rows} transmitters from the file dated {dated.isoformat()}")
        return OK

    def import_(self) -> int:
        from airsweeper.maintain import bring_in
        from airsweeper.sigmf import RecordingError
        from airsweeper.sigmf_bundle import inputs

        catalogue = self.catalogue()
        failures = 0
        for path in self.args.paths:
            for one in sorted(path.glob("*.sigmf-meta")) if path.is_dir() else [path]:
                try:
                    with (
                        diagnostics.operation(one.name, diagnostics.token()),
                        diagnostics.phase("write"),
                        inputs(one, self.args.move) as pairs,
                    ):
                        for pair in pairs:
                            print(
                                f"imported {bring_in(self.folder, catalogue, pair, self.args.move)}"
                            )
                except (RecordingError, OSError) as error:
                    diagnostics.log("skip", "DamagedInput")
                    failures += 1
                    print(f"not imported: {error}", file=sys.stderr)
        catalogue.close()
        return FAILED if failures else OK

    def reanalyse(self) -> int:
        from airsweeper import storage
        from airsweeper.maintain import rename, select

        catalogue = self.catalogue()
        try:
            if self.args.names:
                count = rename(catalogue, self.config.country, plan=self.bandplan)
                print(f"named {count} observations again")
                return OK
            args = self.args
            rows = select(
                catalogue,
                ("done", "failed"),
                args.low,
                args.high,
                since=args.since,
                type_id=args.type,
            )
            for row in rows:
                with (
                    diagnostics.operation(row["name"] + ".sigmf-meta", diagnostics.token()),
                    diagnostics.phase("queue"),
                ):
                    ready = storage.is_prepared(self.folder, row["name"])
                    catalogue.set_state(row["id"], "prepared" if ready else "ready")
            print(f"{len(rows)} recordings will be analysed again" if rows else UNRECORDED)
        finally:
            catalogue.close()
        return OK

    def quiet(self) -> int:
        import json

        from airsweeper.quiet import slices
        from airsweeper.receiver import Suspect

        catalogue = self.catalogue()
        count = 0
        try:
            for one in slices(self.folder, catalogue, self.args.low, self.args.high):
                count += 1
                print(
                    f"{one.low_hz / 1e6:.3f} to {one.high_hz / 1e6:.3f} MHz, {one.radio},"
                    f" {one.recordings} recordings, {one.seconds:.0f} s: {one.verdict()}"
                )
                for line in one.faint:
                    print(
                        f"  only in the average: {line.low_hz / 1e6:.4f} to {line.high_hz / 1e6:.4f} MHz,"
                        f" {line.over_db:+.0f} dB"
                    )
            for row in catalogue.rows(
                "SELECT centre_hz, suspect FROM signal WHERE suspect IS NOT NULL"
                " AND centre_hz > ? AND (? = 0 OR centre_hz < ?) ORDER BY centre_hz",
                (self.args.low, self.args.high, self.args.high),
            ):
                reason = Suspect(**json.loads(row["suspect"])).reason()
                print(f"{row['centre_hz'] / 1e6:.4f} MHz is doubtful. {reason}.")
        finally:
            catalogue.close()
        if not count:
            diagnostics.log("skip", "NoCoverage")
            raise Failure(UNRECORDED)
        return OK

    def cut(self) -> int:
        from airsweeper.maintain import covering, cut

        args = self.args
        count = 0
        catalogue = self.catalogue()
        for meta in covering(self.folder, args.low, args.high):
            try:
                with (
                    diagnostics.operation(meta.file, diagnostics.token()) as op,
                    diagnostics.phase("cut"),
                ):
                    made = cut(
                        self.folder,
                        meta,
                        args.low,
                        args.high,
                        args.out,
                        args.start,
                        args.seconds,
                        catalogue,
                    )
                    if op:
                        op.seconds = made.seconds
            except ValueError as error:
                diagnostics.log("skip", error)
                print(f"{meta.name}: {error}", file=sys.stderr)
                continue
            print(f"wrote {made.file}: {made.seconds:.1f} s at {made.rate_hz} samples a second")
            count += 1
        catalogue.close()
        if not count:
            diagnostics.log("skip", "NoCoverage")
            raise Failure(UNRECORDED)
        return OK

    def join(self) -> int:
        from airsweeper.join import join
        from airsweeper.sigmf import RecordingError

        try:
            for made, count in join(self.args.paths, self.args.out):
                print(f"{made.name}: {count} recordings, {made.seconds:.1f} s")
        except (RecordingError, OSError) as error:
            raise Failure(str(error)) from error
        return OK

    def export(self) -> int:
        from airsweeper.maintain import annotations
        from airsweeper.sigmf import Reader, RecordingError, export_pair, meta_path, read_meta
        from airsweeper.sigmf_bundle import BUNDLES, export

        if (
            self.args.clips
            or self.args.include
            or self.args.out.suffix in BUNDLES
            or self.args.out.name.endswith(".analysis.json")
        ):
            try:
                with closing(self.catalogue()) as catalogue:
                    export(
                        self.folder,
                        catalogue,
                        [self.args.recording, *self.args.include],
                        self.args.out,
                        clips=self.args.clips,
                    )
            except (RecordingError, OSError, ValueError) as error:
                raise Failure(str(error)) from error
            print(f"wrote {self.args.out.name}")
            return OK

        path = meta_path(self.folder.recordings, self.args.recording)
        if path.parent != self.folder.recordings or not path.exists():
            diagnostics.log("skip", "NoCoverage")
            raise Failure(UNRECORDED)
        catalogue = self.catalogue()
        with (
            diagnostics.operation(path.name, diagnostics.token()) as op,
            diagnostics.phase("write"),
            Reader(self.folder.recordings, read_meta(path)) as reader,
        ):
            if op:
                op.seconds = reader.meta.seconds
            try:
                heard = annotations(catalogue, self.args.recording, reader.meta)
                made = export_pair(reader, self.args.out, self.args.recording, heard)
            except RecordingError as error:
                raise Failure(str(error)) from error
            finally:
                catalogue.close()
        print(f"wrote {made.file}")
        return OK

    def retain(self) -> int:
        import sqlite3

        from airsweeper import retention
        from airsweeper.sigmf import RecordingError

        if not self.args.apply and not self.args.dry_run:
            raise ConfigError("choose --dry-run or --apply for derived copies")
        try:
            retention.run(
                self.folder, self.config.retention, apply=self.args.apply, cache=self.args.cache
            )
        except (RecordingError, OSError, ValueError, sqlite3.Error) as error:
            raise Failure(str(error)) from error
        return OK

    def remove(self) -> int:
        from airsweeper.maintain import select
        from airsweeper.storage import remove

        args = self.args
        if not (args.before or args.low or args.high):
            raise ConfigError("say which recordings: --before DATE, --low MHZ or --high MHZ")
        catalogue = self.catalogue()
        try:
            rows = select(catalogue, ("done", "failed"), args.low, args.high, before=args.before)
            if not rows:
                print(UNRECORDED)
                return OK
            size = _size(sum(row["bytes"] for row in rows))
            print(f"{len(rows)} recordings, {size}. Their results are kept.")
            if not args.yes and input("Delete these samples? [y/N] ").strip().lower() != "y":
                print("nothing was deleted")
                return OK
            for row in rows:
                with (
                    diagnostics.operation(row["name"] + ".sigmf-meta", diagnostics.token()),
                    diagnostics.phase("write"),
                ):
                    remove(self.folder, catalogue, row["id"])
            print(f"freed {size}")
        finally:
            catalogue.close()
        return OK

    def detectors(self) -> int:
        from airsweeper.report import markdown, plain

        print(markdown() if self.args.markdown else plain())
        if not self.args.markdown:
            from airsweeper.listen_air_cli import status

            for mode in _LISTEN_MODE_GROUPS["offline aviation"]:
                print(f"Optional listen reader {mode}: {status(mode)}")
        return OK

    def bench(self) -> int:
        from airsweeper.bench import run

        args = self.args
        return run(
            args.profile,
            families=args.family,
            types=args.types,
            background=args.background,
            update=args.update_quality,
            out=args.out,
            jobs=args.jobs,
            trials=args.trials,
            shard=args.shard,
        )

    def record_duo(self) -> int:
        from airsweeper.sources import SourceError
        from airsweeper.sources.duo import controlled, record_duo

        args = self.args
        if bool(args.control_dir) != bool(args.single_config):
            raise ConfigError("use --control-dir and --single-config together")
        try:
            if args.control_dir:
                count = controlled(
                    self.config.radios,
                    self.passes(),
                    args.out,
                    args.fixed_hz,
                    args.control_dir,
                    args.single_config,
                )
            else:
                count = record_duo(self.config.radios, self.passes(), args.out, args.fixed_hz)
        except (SourceError, OSError) as error:
            raise Failure(str(error)) from error
        if not count:
            raise Failure("no slices within the tuner range")
        print(f"recorded {count} folders" if args.control_dir else f"recorded {count} pairs")
        return OK

    def doctor(self) -> int:
        from airsweeper.detectors import detectors, missing_programs
        from airsweeper.sources import SourceError, describe, radios

        problems: list[str] = []
        found = radios(self.config, problems)
        for problem in problems:
            print(f"radio discovery: {problem}")
        for radio in found:
            try:
                info = describe(radio)
                says = f"{info.low_hz / 1e6:.0f} to {info.high_hz / 1e6:.0f} MHz, best rate {info.rates[0] / 1e6:g} MS/s"
                if info.gain_stages:
                    rates = ", ".join(
                        f"{hz / 1e6:g}/{info.usable_hz(hz) / 1e6:g}" for hz in info.rates
                    )
                    says += f", rate/usable MHz: {rates}, stages: {', '.join(info.gain_stages)}"
                    if radio.driver == "sdrplay":
                        says += ", higher reduction means less gain"
                        if info.rx_channels == 2:
                            says += ", tuners 1 and 2"
                        elif radio.device_args.get("mode") == "ST":
                            says += ", tuners 1 and 2 (one at a time)"
            except SourceError as error:
                says = f"problem: {error}"
            if radio.bias_t:
                says += ", antenna power requested, not confirmed (doctor never enables it)"
                if radio.driver == "rtlsdr":
                    says += "; RTL-SDR has no power readback"
            else:
                says += ", antenna power not requested, no power-on confirmation"
            print(f"radio {radio.label} ({radio.driver}): {says}")
        if not found:
            print("radios: none found")
        try:
            keyring = dmr_keyring.load()
        except dmr_keyring.KeyringError as error:
            print(f"DMR keyring: problem: {error}")
        else:
            print(f"DMR keyring entries: {len(keyring.entries) or 'none'}")
        missing = sorted({program for d in detectors() for program in missing_programs(d)})
        print(f"programs missing: {', '.join(missing) or 'none'}")
        self.folder.make()
        path = self.folder.working / "speed.tmp"
        block = os.urandom(8 * 2**20)
        began = time.monotonic()
        with path.open("wb") as out:
            for _ in range(32):
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
        speed = 32 * len(block) / (time.monotonic() - began) / 1e6
        path.unlink()
        print(f"disk: writes {speed:.0f} MB/s, {_size(self.folder.free())} free")
        if speed < 60:
            print(
                "warning: an Airspy at 10 MS/s needs 40 MB/s with room to spare; use a faster disk"
            )
        self._say_country()
        return OK

    def job(self) -> int:
        from airsweeper.analyse import job
        from airsweeper.sigmf import RecordingError

        args = self.args
        try:
            job(
                self.folder,
                args.kind,
                args.name,
                args.recording,
                self.bandplan,
                args.limit,
                args.off,
                self.config,
                serial=args.serial,
            )
        except RecordingError as error:
            raise Failure(str(error)) from error
        return OK


def _hours(hours: float) -> str:
    minutes = round(hours * 60)
    return (
        f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{max(1, minutes)} min"
    )


def _size(count: float) -> str:
    return (
        f"{count / 1e9:.0f} GB"
        if count >= 1e10
        else f"{count / 1e9:.1f} GB"
        if count >= 1e8
        else f"{count / 1e6:.0f} MB"
    )


def _free_near(path: Path) -> int:
    import shutil

    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free


def _listen_modes(argv: Sequence[str]) -> int:
    argparse.ArgumentParser(
        prog="airsweeper listen modes", description="List decoder modes by family."
    ).parse_args(argv)
    for family, modes in _LISTEN_MODE_GROUPS.items():
        print(f"{family}:")
        print(
            fill(
                " ".join(sorted(modes)),
                initial_indent="  ",
                subsequent_indent="  ",
                break_on_hyphens=False,
            )
        )
    return OK


def _local_packet(command: str, argv: Sequence[str]) -> int:
    """Check one whole clip, without registering a detector or changing the catalogue."""
    from airsweeper import local_packets, sigmf

    parser = argparse.ArgumentParser(
        prog=f"airsweeper {command} packet",
        description="Test a local 2-FSK or pulse rule and print one JSON summary.",
    )
    parser.add_argument("rule", type=Path, help="version 1 or 2 TOML packet specification")
    parser.add_argument(
        "clip", type=Path, help="centred SigMF metadata file, up to 4000000 samples"
    )
    args = parser.parse_args(argv)
    try:
        spec = local_packets.load(args.rule)
    except (OSError, ValueError) as error:
        print(f"{parser.prog}: {error}", file=sys.stderr)
        return USAGE

    try:
        meta = sigmf.read_meta(args.clip)
        # The burst gate needs the entire clip. Never decide on just a prefix
        # or splice a candidate across missing samples.
        if not 0 < meta.samples <= 4_000_000 or meta.gaps or meta.dropped:
            raise sigmf.RecordingError("expected 1 to 4000000 samples without gaps")
        if not spec.supports_rate(meta.rate_hz):
            raise sigmf.RecordingError("sample rate outside the range for this packet rule")
        if not meta.frames and (args.clip.parent / meta.file).stat().st_size != (
            meta.samples * meta.sample_bytes
        ):
            raise sigmf.RecordingError("sample count does not match the data file")
        with sigmf.Reader(args.clip.parent, meta) as reader:
            iq = reader.read(0, meta.samples)
    except (OSError, ValueError, sigmf.RecordingError) as error:
        print(f"{parser.prog}: {error}", file=sys.stderr)
        return FAILED

    print(json.dumps(local_packets.measure(spec, iq, meta.rate_hz)))
    return OK


def main(argv: Sequence[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if values[:1] == ["archive"]:
        from airsweeper import archive

        return archive.command(values[1:])
    if values[:2] == ["integrations", "sondehub"]:
        from airsweeper.sondehub_command import command as sondehub

        return sondehub(values[2:], prog="airsweeper integrations sondehub")
    if (
        len(values) >= 2
        and values[0] == "viewer"
        and values[1]
        in (
            "import-sweep",
            "import-catalogue",
            "import-artemis",
            "build-clips",
            "bulk-clips",
            "backfill-unknown-shapes",
        )
    ):
        try:
            from airsweeper.viewer import (
                build_clips,
                bulk_clips,
                import_artemis,
                import_catalogue,
                import_sweep,
                unknown_shape_backfill,
            )
        except ImportError as error:
            print(f"the viewer needs the search extra: {error.name} is missing", file=sys.stderr)
            return FAILED
        commands = {
            "import-sweep": import_sweep.main,
            "import-catalogue": import_catalogue.main,
            "import-artemis": import_artemis.main,
            "build-clips": build_clips.main,
            "bulk-clips": bulk_clips.main,
            "backfill-unknown-shapes": unknown_shape_backfill.main,
        }
        return commands[values[1]](values[2:])
    if values[:1] == ["cluster"]:
        from airsweeper.harvest import cluster

        return cluster.main(values[1:], prog="airsweeper cluster")
    if values[:1] == ["cluster-plan"]:
        from airsweeper.harvest import planner

        return planner.main(values[1:])
    if values[:1] == ["cluster-check"]:
        from airsweeper.harvest import preflight

        return preflight.main(values[1:])
    if values[:2] == ["listening", "export"]:
        try:
            from airsweeper.viewer.listening_export import command as export_listening
        except ModuleNotFoundError as error:
            print(
                f"listening export needs the search extra: {error.name} is missing", file=sys.stderr
            )
            return FAILED
        return export_listening(values[2:])
    if values[:2] in (["analyse", "packet"], ["listen", "packet"]):
        return _local_packet(values[0], values[2:])
    if values[:2] == ["listen", "station"]:
        from airsweeper.station_command import command as station

        return station(values[2:])
    if values[:2] == ["listen", "modes"]:
        return _listen_modes(values[2:])
    if values[:2] == ["listen", "conversations"]:
        from airsweeper.listen_conversations import command as conversations

        return conversations(values[2:])
    if values[:2] == ["listen", "enhance"]:
        from airsweeper.listen_enhance import command as enhance

        return enhance(values[2:])
    if values[:2] == ["listen", "speakers"]:
        from airsweeper.listen_profiles import command as speakers

        return speakers(values[2:])
    if values[:2] == ["listen", "transcribe"]:
        from airsweeper.listen_transcribe import command as transcribe

        return transcribe(values[2:])
    if len(values) >= 2 and values[0] == "listen" and values[1] in ("sync", "embed"):
        from airsweeper.listen_search import command as search_command

        return search_command(values[1:])
    if len(values) >= 2 and values[0] == "listen" and values[1] in ("import", "query"):
        from airsweeper.listen_store import command as store_command

        return store_command(values[1:])
    args = _parser().parse_args(values)
    if args.command == "decoder-programs":
        from airsweeper.decoder_programs import inventory

        if args.mode == "fetch":
            from airsweeper.decoder_install import fetch_programs

            return fetch_programs(args.program, accept_terms=args.accept_terms, source=args.input)
        report = inventory(extras_only=args.mode == "list")
        if args.json:
            print(json.dumps(report))
        elif args.mode == "list":
            print(f"Architecture: {report['architecture']}")
            for row in report["programs"]:
                print(
                    f"{row['program']} ({', '.join(row['readers'])}): {row['source']}, extra: {row['extra_state']}"
                )
                if row["reason"]:
                    print(f"  {row['licence']}. {row['reason']}")
                    print(f"  Terms: {row['terms']}")
                    if row["download_available"]:
                        print(f"  airsweeper decoder-programs fetch {row['program']}")
                    elif not row["local_kit"]:
                        print("  Manual installation: see the extra decoder guide.")
                if row["expected_version"]:
                    print(
                        f"  Expected: {row['expected_version']}. Reported: {row['extra_version'] or 'unknown'}."
                    )
                print(f"  {row['action']}")
        else:
            print(f"Architecture: {report['architecture']}")
            print("Program\tAvailability\tVersion\tReaders")
            for row in report["programs"]:
                print(
                    f"{row['program']}\t{row['availability']}\t{row['version'] or 'unknown'}\t"
                    + ", ".join(row["readers"])
                )
        return OK
    # a stop asked for by Docker or systemd should end every command as Ctrl+C does
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        worker = args.command == "_job"
        role = args.kind if worker else args.command
        with diagnostics.command(role, worker=worker, once=getattr(args, "once", False)) as run:
            with diagnostics.phase("load"):
                app = App(args)
                command: Callable[[], int] = getattr(
                    app,
                    {"import": "import_", "_job": "job"}.get(
                        args.command, args.command.replace("-", "_")
                    ),
                )
            with diagnostics.phase("stage"):
                result = command()
            if run and result:
                run.error = "ExitCode"
                run.reported = run.child_error is not None
            return result
    except ConfigError as error:
        print(f"airsweeper: {error}", file=sys.stderr)
        return USAGE
    except Failure as error:
        print(f"airsweeper: {error}", file=sys.stderr)
        return FAILED
    except KeyboardInterrupt:
        return OK


if __name__ == "__main__":
    sys.exit(main())

"""An offline helper edit makes both hit and no-hit intervals eligible for replay."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper.cli import main
from airsweeper.harvest import decode
from airsweeper.harvest.decode import build, reader_inputs
from airsweeper.harvest.move import differences
from airsweeper.harvest.store import fingerprint
from airsweeper.synth import amateur, polled_fsk, pulses, srd, telemetry
from airsweeper.synth.scene import mix, write_scene
from tests.test_ci_dependencies import imports

HZ = 144_144_000


def test_reader_input_selection(tmp_path, monkeypatch, capsys):
    reader = "packet-repeated-ppm"
    width = _recordings(tmp_path, reader)
    data = ["--data", str(tmp_path)]
    channel = f"{HZ}:{width}:observe"
    assert (
        main(["harvest", *data, "--jobs", "1", "--retain", "--channel", channel, str(tmp_path)])
        == 0
    )
    replay = ["backfill", *data, "--kind", "signal", "--reader", reader, "--read-from", "original"]
    assert main([*replay, "--apply"]) == 0
    capsys.readouterr()
    package = Path(__file__).resolve().parents[1] / "src" / "airsweeper"
    read = Path.read_bytes

    def outstanding(dependency, expected):
        def edited(path):
            return read(path) + (b"# edit" if path == package / dependency else b"")

        build.cache_clear()
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", edited)
            assert main(replay) == 0
            assert f"{expected} outstanding cuts" in capsys.readouterr().out, dependency

    try:
        outstanding("viewer/app.py", 0)
        outstanding("web/app.py", 0)
        outstanding("live/service.py", 0)
        outstanding("config.py", 2)
        outstanding("listen_pulses.py", 2)
        outstanding("listen_aprs.py", 0)
        outstanding("model.py", 2)
        # Leave the changed build cached. No original means no replay, even
        # when both a found interval and an empty one are now stale.
        for stem in ("hit", "quiet"):
            original = tmp_path / f"{stem}.sigmf-data"
            original.rename(original.with_suffix(".offline"))
        assert main([*replay, "--apply"]) == 1
        assert "0 outstanding cuts" in capsys.readouterr().out
        with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
            assert db.execute(
                "select state from interval_work where decoder=? order by path", (reader,)
            ).fetchall() == [("found",), ("empty",)]
    finally:
        build.cache_clear()


@pytest.mark.parametrize(
    ("dependency", "affected"),
    [
        ("viewer/app.py", set()),
        ("viewer/layout.toml", set()),
        ("web/app.py", set()),
        ("live/service.py", set()),
        (
            "harvest/broadcast.py",
            {"broadcast-fm", "metadata-dab", "metadata-gsm", "metadata-rds", "metadata-wfm"},
        ),
        # The OFDM module imports dab_fic when the weak-mode module loads.
        ("dab_fic.py", {"metadata-dab", "ft4", "freedv-rade", "js8"}),
        ("listen_gsm_broadcast.py", {"metadata-gsm"}),
        ("harvest/mobile.py", {"metadata-lte", "metadata-nr"}),
        ("station_search.py", {"metadata-lte"}),
        ("nr_search.py", {"metadata-nr"}),
        ("lte_sib.py", {"metadata-lte", "metadata-nr"}),
        ("config.py", None),
        ("telemetry.py", None),
        ("listen_sgb.py", {"beacon-406-sgb", "packet-beacon-406-sgb"}),
        pytest.param(
            "listen_acars_apps.py",
            {
                "packet-acars",
                "packet-inmarsat-aero-600",
                "packet-inmarsat-aero-1200",
                "packet-inmarsat-aero-10500",
                "packet-inmarsat-aero-8400",
                "packet-vdl2",
            },
            id="acars-app-input",
        ),
        pytest.param("data/packets/cc-76800.toml", {"packet-cc-76800", "srd"}, id="cc76-rule"),
        pytest.param("data/packets/e9ca.toml", {"packet-e9ca", "srd"}, id="e9ca-rule"),
        pytest.param("data/packets/fhss-23000.toml", {"packet-fhss-23000", "srd"}, id="hop-rule"),
        pytest.param("data/packets/fsk-2504.toml", {"packet-fsk-2504", "srd"}, id="pattern-rule"),
        pytest.param("data/packets/mbus-n-b.toml", {"packet-mbus-n-b", "srd"}, id="nb-rule"),
        pytest.param("data/packets/mbus-2400.toml", {"packet-mbus-2400", "srd"}, id="n24-rule"),
        pytest.param(
            "data/packets/paired-fsk.toml", {"packet-paired-fsk", "srd"}, id="paired-rule"
        ),
        pytest.param(
            "data/packets/paired-2400.toml", {"packet-paired-2400", "srd"}, id="sum8-rule"
        ),
        pytest.param(
            "data/packets/ppm-24.toml", {"packet-repeated-ppm", "burst-formats"}, id="ppm24-rule"
        ),
        pytest.param(
            "data/packets/ppm-36.toml", {"packet-repeated-ppm", "burst-formats"}, id="ppm36-rule"
        ),
        pytest.param("data/packets/si443x.toml", {"packet-si443x", "srd"}, id="si443x-rule"),
        pytest.param(
            "data/packets/telemetry-crc8.toml", {"packet-telemetry-crc8", "srd"}, id="tele-rule"
        ),
    ],
)
def test_service_edits_preserve_installed_reader_stamps(monkeypatch, dependency, affected):
    package = Path(decode.__file__).parents[1]
    readers = set(decode.registry()) | decode.EXTRA
    assert {"observe", "packet-repeated-ppm", "vdl2"} <= readers
    expected = readers if affected is None else affected
    before = {name: build(name) for name in readers}
    # No viewer TOML ships yet. Include one in the installed file listing
    # without writing into the package under test.
    listing = Path.rglob
    read = Path.read_bytes
    table = package / "viewer" / "layout.toml"

    def installed(path, pattern):
        yield from listing(path, pattern)
        if path == package and pattern == "*" and package / dependency == table:
            yield table

    def edited(path):
        if path == table:
            return b"columns = 2"
        return read(path) + (b"# edit" if path == package / dependency else b"")

    build.cache_clear()
    try:
        monkeypatch.setattr(Path, "rglob", installed)
        monkeypatch.setattr(Path, "read_bytes", edited)
        changed = {name for name in readers if build(name) != before[name]}
        assert changed == expected, (
            "viewer-only changes invalidated installed readers"
            if dependency.startswith("viewer/")
            else dependency
        )
    finally:
        build.cache_clear()

    tools = {"runtime": {"python": "synthetic"}, "readers": {name: {} for name in readers}}
    old = {"files": {dependency: "a" * 64}, "tools": tools}
    new = {"files": {dependency: "b" * 64}, "tools": tools}
    assert {name for name in readers if dependency in differences(old, new, name)} == expected


def test_service_release_inputs_do_not_hide_unknown_or_runtime_changes():
    services = {"viewer/api/new.py", "web/layout.toml", "live/rules.toml", "web/static/app.js"}
    shared = {"viewer_config.py", "livefeed/reader.py", "data/web/rules.toml", "config.py"}
    for name in ("observe", "retired-reader"):
        tools = {"runtime": {"python": "one"}, "readers": {name: {}}}
        old = {"files": {}, "tools": tools}
        new = {
            "files": dict.fromkeys(services | shared, "a" * 64),
            "tools": {**tools, "runtime": {"python": "two"}},
        }
        assert differences(old, new, name) == sorted(shared | {"runtime:python"})
        assert differences(new, old, name) == differences(old, new, name)


def test_reader_input_transitive_helper(monkeypatch):
    readers = {"packet-ax25", "packet-fx25", "observe", "packet-repeated-ppm"}
    read = Path.read_bytes

    def edited(path):
        return read(path) + (b"# edit" if path.name == "listen_aprs.py" else b"")

    before = {name: fingerprint([], name) for name in readers}
    build.cache_clear()
    try:
        monkeypatch.setattr(Path, "read_bytes", edited)
        changed = {name for name in readers if fingerprint([], name) != before[name]}
        assert changed == {"packet-ax25", "packet-fx25"}, "wrong APRS helper consumers"
    finally:
        build.cache_clear()


def test_reader_modules_do_not_load_services():
    """The stamp excludes services. Import readers without the test runner's own imports."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from importlib import import_module
from airsweeper.harvest import decode

for path in sorted(decode._SCOPED_INPUTS):
    if path.endswith(".py"):
        import_module("airsweeper." + path[:-3].replace("/", "."))
for name in ("harvest.stream", "harvest.calls", "harvest.store", "listen.decoder",
             "listen.bank", "channel"):
    import_module("airsweeper." + name)
services = {"airsweeper.viewer", "airsweeper.web", "airsweeper.live"}
unexpected = services.intersection(sys.modules)
if unexpected:
    raise RuntimeError(f"Reader imported excluded services: {sorted(unexpected)}")
""",
        ],
        check=True,
        timeout=60,
    )


def test_reader_input_imports():
    """Walk static imports from registered clear readers, including lazy imports."""
    package = Path(decode.__file__).parents[1]
    sources = {
        path.relative_to(package).with_suffix("").as_posix().replace("/", "."): path
        for path in package.rglob("*.py")
    }
    roots = {
        name: detector.examine.__module__.removeprefix("airsweeper.")
        for name, detector in decode.registry().items()
    }
    roots.update({f"packet-{mode}": module for mode, module in decode.MODULES.items()})
    roots.update(
        {
            name: module.__name__.removeprefix("airsweeper.")
            for name, module in decode.signalling.MODULES.items()
        }
    )
    roots.update({f"listen-{mode}": "listen.analogue" for mode in decode.events.ANALOGUE})
    roots.update({"listen-dstar": "listen.dstar", "listen-dstar-data": "listen.dstar"})

    # Stop at shared infrastructure and opaque implementations. Check the
    # dependency on the module itself, without opening it or invoking readers.
    leaves = {
        "channel",
        "model",
        "candidates",
        "survey",
        "slicing",
        "detectors.base",
        "listen.bank",
        "listen.decoder",
        "listen.recordings",
        "listen.sync",
        "listen.positions",
        "listen_store",
        "detectors.alternation",
        "detectors.cellular",
        "detectors.dmr_short_lc",
        "detectors.fourfsk",
        "detectors.mains",
        "detectors.qam_packet",
        "detectors.srd",
        "detectors.telemetry",
        "detectors.tetra",
        "detectors.trunking",
        "listen_dmr",
        "listen_ffsk_sync",
        "listen_home",
        "listen_mesh",
        "listen_meters",
        "listen_paging",
        "listen_pulse_train",
        "listen_pulses",
        "listen_qam_packet",
        "listen_sensors",
        "listen_sigfox",
        "listen_sondes",
        "listen_space",
        "listen_srd",
        "listen_waveforms",
    }
    # Shared modules implement multiple independent modes. Only follow a
    # conditional import for the modes which actually use that helper.
    modes = {
        ("detectors.amateur", "varicode"): {"psk31"},
        ("detectors.aviation", "detectors.amateur"): {"ils", "packet-dme", "packet-nav-ident"},
        ("detectors.aviation", "detectors.reed_solomon"): {"vdl2", "packet-vdl2", "packet-uat"},
        ("detectors.satellite", "listen_sgb"): {"beacon-406-sgb"},
    }
    missing = {}
    for reader, root in roots.items():
        pending = [root]
        if reader == "listen-nfm":
            pending.extend(("listen.calling", "listen.tones"))
        seen = set()
        while pending:
            module = pending.pop()
            if module in seen:
                continue
            seen.add(module)
            if module in leaves:
                continue
            # Readers use diagnostics inside an existing job. As in the bench
            # import walk, the command-entry branches that initialise whole
            # reader registries are not part of a per-reader call graph.
            for imported in imports(
                f"airsweeper.{module}", sources[module], module == "diagnostics"
            ):
                if not imported.startswith("airsweeper."):
                    continue
                child = imported.removeprefix("airsweeper.")
                active = modes.get((module, child))
                if child in sources and (active is None or reader in active):
                    pending.append(child)
        expected = {sources[module].relative_to(package).as_posix() for module in seen}
        if absent := expected - reader_inputs(reader, expected):
            missing[reader] = sorted(absent)
    assert not missing, f"reader imports missing from fingerprints: {missing}"


def test_unclassified_release_inputs_are_shared():
    unknown = {"future/reader.py", "data/new-rule.toml", "extra.py"}
    inventory = unknown | {"listen_pulses.py", "listen_aprs.py", "model.py"}
    for name in ("observe", "metadata-rds", "listen-am", "packet-ax25", "vdl2", "gen2-query"):
        selected = reader_inputs(name, inventory)
        assert unknown | {"model.py"} <= selected
        assert "listen_pulses.py" not in selected
        assert ("listen_aprs.py" in selected) == (name == "packet-ax25")


@pytest.mark.parametrize(
    ("dependency", "affected"),
    [
        pytest.param(
            "detectors/lora.py",
            {
                "lora",
                "widechirp",
                "packet-lora",
                "packet-lorawan",
                "packet-meshtastic",
                "packet-meshcore",
            },
            id="widechirp",
        ),
        pytest.param(
            "listen_sgb.py", {"beacon-406-sgb", "packet-beacon-406-sgb"}, id="beacon-helper"
        ),
        pytest.param(
            "detectors/reed_solomon.py",
            {"packet-uat", "packet-vdl2", "vdl2", "beacon-406-sgb", "packet-beacon-406-sgb"},
            id="beacon-fec",
        ),
        ("detectors/aviation.py", {"packet-acars", "packet-uat", "packet-vdl2", "vdl2"}),
        pytest.param("listen_acars.py", {"packet-acars", "packet-vdl2"}, id="embedded-acars-input"),
        pytest.param(
            "detectors/hdlc.py",
            {"packet-vdl2", "listen-aprs", "packet-ax25", "listen-dstar", "listen-dstar-data"},
            id="clear-hdlc",
        ),
        pytest.param(
            "listen_aprs.py",
            {
                "listen-aprs",
                "packet-ax25",
                "listen-dstar",
                "listen-dstar-data",
                "packet-lora",
                "packet-meshcore",
            },
            id="clear-aprs",
        ),
        pytest.param("detectors/amateur.py", {"listen-sstv"}, id="clear-sstv"),
        ("listen_wefax.py", {"listen-wefax"}),
        ("listen_amateur.py", {"listen-wefax", "listen-sstv"}),
        ("gen2.py", {"gen2-query"}),
    ],
)
def test_reader_input_families(monkeypatch, dependency, affected):
    readers = {
        "lora",
        "widechirp",
        "beacon-406-sgb",
        "packet-beacon-406-sgb",
        "beacon-406",
        "packet-acars",
        "packet-uat",
        "packet-vdl2",
        "vdl2",
        "packet-lora",
        "packet-meshcore",
        "packet-meshtastic",
        "packet-lorawan",
        "packet-ax25",
        "listen-aprs",
        "listen-dstar",
        "listen-dstar-data",
        "listen-sstv",
        "listen-wefax",
        "listen-am",
        "observe",
        "gen2-query",
        "carrier-keying",
    }
    package = Path(__file__).resolve().parents[1] / "src" / "airsweeper"
    read = Path.read_bytes

    def edited(path):
        return read(path) + (b"# edit" if path == package / dependency else b"")

    before = {name: build(name) for name in readers}
    build.cache_clear()
    try:
        monkeypatch.setattr(Path, "read_bytes", edited)
        saved = {name for name in readers if build(name) != before[name]}
        tools = {"runtime": {"python": "synthetic"}, "readers": {name: {} for name in readers}}
        old = {"files": {dependency: "a" * 64}, "tools": tools}
        new = {"files": {dependency: "b" * 64}, "tools": tools}
        planned = {name for name in readers if dependency in differences(old, new, name)}
        assert (saved, planned) == (affected, affected), "wrong saved or planned helper consumers"
    finally:
        build.cache_clear()


def _recordings(folder, reader):
    rng = np.random.default_rng(7)
    match reader:
        case "listen-psk31":
            wave, rate, width = amateur.psk31(rng, 5), 12000, 6500
        case "packet-repeated-ppm":
            wave, rate = pulses.ppm(rng, 36, 3)
            width = 90000
        case "packet-fsk-30000":
            wave, rate = pulses.fsk(rng, 25)
            width = 90000
        case "packet-telemetry-crc8":
            rate, width = 500000, 120000
            wave = resample_poly(srd.telemetry(rng), rate, 387240)
        case "packet-fsk-2504":
            wave, rate, width = srd.pattern(rng), 500000, 180000
        case "packet-polled-20000":
            wave, rate, width = polled_fsk.polls(rng, 0.7), polled_fsk.RATE, 50000
        case "packet-pulse-12":
            wave, rate, width = telemetry.pulse_train(rng), telemetry.RATE, 15000
        case "packet-ffsk-3b28":
            wave, rate, width = telemetry.ffsk(rng), telemetry.RATE, 12500
        case _:
            raise ValueError(reader)
    lead = rate // 20 if reader.startswith("packet-") else 0
    noise = mix([], HZ, rate, max(0.8, (lead + len(wave)) / rate), rng, noise_rms=0.001)
    hit = noise.copy()
    hit[lead : lead + len(wave)] += 0.4 * wave
    write_scene(folder, "hit", hit, HZ, rate)
    write_scene(folder, "quiet", noise, HZ, rate)
    return width


@pytest.mark.parametrize(
    ("reader", "dependency"),
    [
        pytest.param("listen-psk31", "detectors/amateur.py", id="psk31-detector"),
        pytest.param("listen-psk31", "varicode.py", id="psk31-alphabet"),
        pytest.param("packet-repeated-ppm", "listen_pulses.py", id="pulse-reader"),
        pytest.param("packet-repeated-ppm", "detectors/burst_formats.py", id="ppm-helper"),
        pytest.param("packet-repeated-ppm", "data/packets/ppm-24.toml", id="ppm24-replay"),
        pytest.param("packet-repeated-ppm", "data/packets/ppm-36.toml", id="ppm36-replay"),
        pytest.param("packet-fsk-30000", "detectors/burst_formats.py", id="fsk-helper"),
        pytest.param(
            "packet-fsk-30000", "data/packets/fsk-length-30k.toml", id="packet-spec-replay"
        ),
        pytest.param("packet-fsk-2504", "detectors/srd.py", id="pattern-helper"),
        pytest.param("packet-fsk-2504", "data/packets/fsk-2504.toml", id="pattern-replay"),
        pytest.param("packet-telemetry-crc8", "detectors/srd.py", id="telemetry-helper"),
        pytest.param("packet-polled-20000", "detectors/polled_fsk.py", id="polled-helper"),
        pytest.param("packet-pulse-12", "listen_pulse_train.py", id="train-reader"),
        pytest.param("packet-ffsk-3b28", "listen_ffsk_sync.py", id="ffsk-reader"),
    ],
)
def test_helper_edits_make_completed_cuts_outstanding(
    tmp_path, capsys, monkeypatch, reader, dependency
):
    width = _recordings(tmp_path, reader)
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--jobs",
                "1",
                "--retain",
                "--channel",
                f"{HZ}:{width}:observe",
                str(tmp_path),
            ]
        )
        == 0
    )
    replay = [
        "backfill",
        "--data",
        str(tmp_path),
        "--kind",
        "signal",
        "--reader",
        reader,
        "--read-from",
        "original",
    ]
    assert main([*replay, "--apply"]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        assert db.execute(
            "select path,state from interval_work where decoder=? order by path", (reader,)
        ).fetchall() == [
            (str(tmp_path / "hit.sigmf-meta"), "found"),
            (str(tmp_path / "quiet.sigmf-meta"), "empty"),
        ]
    capsys.readouterr()
    assert main(replay) == 0
    assert "0 outstanding cuts" in capsys.readouterr().out

    other_family = "packet-repeated-ppm" if reader == "listen-psk31" else "listen-psk31"
    controls = ["observe", "listen-ft8", "packet-pocsag", other_family]
    if dependency == "detectors/burst_formats.py":
        controls.append("packet-fsk-2504")
    elif dependency == "detectors/srd.py":
        controls.append("packet-fsk-30000")
    unchanged = {name: build(name) for name in controls}
    read_bytes = Path.read_bytes
    source_path = Path(__file__).resolve().parents[1] / "src" / "airsweeper" / dependency

    def edited(path):
        data = read_bytes(path)
        return data + b"\n# simulated source edit\n" if path == source_path else data

    build.cache_clear()
    try:
        with monkeypatch.context() as patched:
            patched.setattr(Path, "read_bytes", edited)
            assert main(replay) == 0
            assert "2 outstanding cuts" in capsys.readouterr().out, (
                "dependency edit did not invalidate found and empty cuts"
            )
            assert {name: build(name) for name in controls} == unchanged
    finally:
        build.cache_clear()


@pytest.mark.parametrize(
    ("dependency", "affected"),
    [
        (
            "detectors/srd.py",
            {
                "packet-zwave",
                "packet-wmbus",
                "packet-e9ca",
                "packet-sigfox",
                "packet-x3d",
                "packet-toyota-tpms",
                "packet-telemetry-crc8",
                "cc50",
                "telemetry",
            },
        ),
        ("listen_srd.py", {"packet-zwave", "packet-wmbus", "packet-e9ca", "packet-telemetry-crc8"}),
        ("growatt_link.py", {"packet-si443x"}),
        pytest.param(
            "packet_spec.py", {"packet-fsk-30000", "burst-formats"}, id="packet-spec-engine"
        ),
        pytest.param(
            "data/packets/fsk-length-30k.toml",
            {"packet-fsk-30000", "burst-formats"},
            id="packet-spec-rule",
        ),
        ("detectors/amateur.py", {"ft4", "js8", "freedv-rade", "ft8"}),
        ("detectors/weak_modes.py", {"ft4", "js8", "freedv-rade"}),
        ("dvbt.py", {"ft4", "js8", "freedv-rade"}),
        pytest.param("detectors/fast_pair.py", {"fast-pair"}, id="fast-pair-detector"),
        pytest.param(
            "framing.py",
            {
                "fast-pair",
                "packet-telemetry-crc8",
                "packet-x3d",
                "packet-toyota-tpms",
                "packet-ramses2",
            },
            id="fast-pair-framing",
        ),
        pytest.param("packet_rules.py", {"fast-pair"}, id="fast-pair-loader"),
        pytest.param("data/packets/repeated-fsk-header.toml", {"fast-pair"}, id="fast-pair-rule"),
        ("detectors/cc50.py", {"packet-cc-50000", "cc50"}),
        pytest.param("data/packets/cc-50000.toml", {"packet-cc-50000", "cc50"}, id="cc50-rule"),
        ("detectors/telemetry.py", {"telemetry", "telemetry-4fsk", "packet-wize-ld1200"}),
        ("detectors/aviation.py", {"packet-dme", "packet-nav-ident"}),
        ("detectors/hdlc.py", {"packet-ax25", "packet-il2p", "packet-fx25", "packet-fec"}),
        ("listen_sensors.py", {"packet-telemetry-crc8", "packet-sensor-rtl433", "packet-x3d"}),
        (
            "detectors/sensors.py",
            {
                "packet-sensor-rtl433",
                "packet-tyre-rtl433",
                "packet-x3d",
                "packet-eurochron",
                "packet-toyota-tpms",
            },
        ),
        (
            "data/rtl_433.toml",
            {
                "packet-sensor-rtl433",
                "packet-tyre-rtl433",
                "packet-x3d",
                "packet-eurochron",
                "packet-toyota-tpms",
            },
        ),
        ("lora_body.py", {"packet-lora", "packet-lorawan", "packet-meshtastic", "packet-meshcore"}),
        (
            "detectors/lora.py",
            {"packet-lora", "packet-lorawan", "packet-meshtastic", "packet-meshcore"},
        ),
    ],
)
def test_imported_dependency_changes_cached_cut_fingerprint(monkeypatch, dependency, affected):
    readers = affected | {
        "observe",
        "listen-am",
        "packet-fsk-30000",
        "packet-repeated-ppm",
        "packet-polled-20000",
        "packet-sensor-rtl433",
        "packet-telemetry-crc8",
        "packet-lora",
        "packet-x3d",
    }
    if "burst-formats" in affected:
        readers.add("packet-fsk-2504")
    source = Path(__file__).resolve().parents[1] / "src" / "airsweeper" / dependency
    read_bytes = Path.read_bytes

    def edited(path):
        return read_bytes(path) + (b"\n# synthetic edit\n" if path == source else b"")

    def snapshot():
        build.cache_clear()
        return {name: fingerprint([{"start": 0}], name) for name in readers}

    before = snapshot()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", edited)
            after = snapshot()
            assert after == snapshot()
            assert {name for name in readers if before[name] != after[name]} == affected, (
                "wrong readers invalidated by " + dependency
            )
    finally:
        build.cache_clear()

"""Optional file adapters, using invented signals and offline stand-ins only."""

import sys
from datetime import UTC, datetime
from importlib import import_module

import numpy as np
import pytest

from airsweeper.listen_readers import ReaderError
from airsweeper.synth import satellite


@pytest.fixture(params=["iridium", "inmarsat-c"])
def channel(request, tmp_path, monkeypatch):
    mode = request.param
    rng = np.random.default_rng(7)
    if mode == "iridium":
        tool = "iridium-sniffer"
        hz, rate = 1624500000, 1000000
        iq = satellite.iridium(rng, 0.09).repeat(5)
        extra = []
        help_text = "--file --format cf32 --sample-rate --center-freq RAW"
    else:
        tool = "inmarsat-sniffer"
        hz, rate = 1537100000, 12000
        iq = satellite.inmarsat_c(rng, 0.09)
        extra = ["--mode=stdc", "--satellite=AF1", "--feed"]
        help_text = (
            "--file --format cf32 --sample-rate --mode stdc --satellite --feed JSON lines to stdout"
        )
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("IRIDIUM_PARSER", str(tmp_path / "parser.py"))
    expected = tmp_path / "expected"
    iq.astype("<c8").tofile(expected)

    def install(body, *, compatible=True):
        path = tmp_path / tool
        help_line = f"Usage: {tool} {help_text}" if compatible else "other tool"
        path.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\nfrom pathlib import Path\n"
            "assert Path.cwd().samefile(os.environ['HOME'])\n"
            "assert 'IRIDIUM_PARSER' not in os.environ\n"
            "if sys.argv[1:] == ['--help']:\n"
            f"    print({help_line!r}, file=sys.stderr)\n    sys.exit(0)\n"
            "assert sys.argv[1] == '-f'\n"
            f"assert sys.argv[3:] == {['--format=cf32', '-r', str(rate), '-c', str(hz), *extra]!r}\n"
            f"assert Path(sys.argv[2]).read_bytes() == Path({str(expected)!r}).read_bytes()\n"
            "print('Active channels: 1 (2 CPU cores)', file=sys.stderr)\n"
            "print('STD-C EGC decoder: active', file=sys.stderr)\n" + body
        )
        path.chmod(0o700)

    def decode():
        adapter = import_module("airsweeper.listen_space_sniffers")
        return list(adapter.read(iq, rate, mode, centre=hz))

    def listen():
        from airsweeper.listen import decode_channel
        from airsweeper.listen.recordings import Cut

        cut = Cut(
            tmp_path / "unused",
            datetime(2026, 1, 1, tzinfo=UTC),
            rate,
            hz,
            len(iq),
            "ci8",
            128,
            0,
            None,
            (),
        )
        return decode_channel(cut, hz, iq, tool, work=tmp_path)

    return tool, install, decode, listen


def test_space_sniffer_public_headers_only(channel, tmp_path):
    tool, install, decode, listen = channel
    if tool == "iridium-sniffer":
        install(
            "print('RAW: invented 0910.0000 1624500000 N:01.00-01.00 I:00000000000 100% 1.0 2 0011')"
        )
        parser = tmp_path / "parser.py"
        parser.write_text(
            f"#!{sys.executable}\n"
            "import sys, json\n"
            "assert sys.stdin.read().startswith('RAW: invented ')\n"
            "kind = sys.argv[4]\n"
            "assert sys.argv[1:] == ['-e', '-p', '--filter', kind, '-o', 'json']\n"
            "assert kind in ('IridiumBCMessage', 'IridiumRAMessage')\n"
            "print(json.dumps(dict(type=kind, timestamp=910, ra_int=4, ra_ts=1, ra_bc_sb=3, "
            "sv_id=1, beam_id=3, slot=0, paging=['omitted'], payload='omitted')))\n"
            "if kind == 'IridiumBCMessage':\n"
            "    print(json.dumps(dict(type=kind, timestamp=910, slot=0, sv_id=True, beam_id=-1)))\n"
        )
        parser.chmod(0o700)
        rows = decode()
        assert [(delay, check) for delay, check, _ in rows] == [
            (0, "IBC BCH and parity"),
            (0, "IBC BCH and parity"),
            (0, "IRA BCH and parity"),
        ]
        # frame_output.c bases timestamps on the second of the first burst, not sample zero.
        common = {
            "type": "iridium",
            "timing": "window",
            "time_window_s": 0.09,
            "burst_clock_ms": 910,
        }
        assert [fields for _, _, fields in rows] == [
            {**common, "variant": "IBC", "slot": 0, "sv_id": 1, "beam_id": 3},
            {**common, "variant": "IBC", "slot": 0},
            {
                **common,
                "variant": "IRA",
                "ra_int": 4,
                "ra_ts": 1,
                "ra_bc_sb": 3,
                "sv_id": 1,
                "beam_id": 3,
            },
        ]
    else:
        install(
            "import json\n"
            "for kind, service, extra in [('message', 4, {}), ('egc', 2, {}), ('egc', 0x72, {}), "
            "('egc', 0x33, {}), ('egc', 4, {'mes_id': 123}), ('egc', 4, {'encrypted': True}), "
            "('egc', 4, {'protected': True}), ('egc', 4, {'presentation': 7}), ('egc', 4, {})]:\n"
            "    print(json.dumps(dict(source='inmarsat-sniffer', type=kind, descriptor='0xB1', "
            "service=service, priority=1, text='public bulletin', station='omitted', **extra)))\n"
        )
        rows = decode()
        assert rows == [
            (
                0.0,
                None,
                {
                    "type": "inmarsat-c",
                    "variant": "SafetyNET",
                    "descriptor": "0xB1",
                    "service": 4,
                    "priority": 1,
                    "timing": "window",
                    "time_window_s": 0.09,
                    "certainty": "measured",
                },
            ),
        ]

    batch = listen()
    expected = batch.messages if tool == "iridium-sniffer" else batch.observations
    assert [(row["check"], row["decoded"]) for row in expected] == [
        (check, fields) for _, check, fields in rows
    ]


def test_space_sniffer_empty(channel, tmp_path):
    tool, install, decode, _ = channel
    install("pass")
    if tool == "iridium-sniffer":
        parser = tmp_path / "parser.py"
        parser.write_text("import sys\nassert not sys.stdin.read()\n")
    assert not decode()


@pytest.mark.parametrize("failure", ["missing", "incompatible", "nonzero", "malformed"])
def test_space_sniffer_errors(channel, failure):
    tool, install, decode, _ = channel
    if failure != "missing":
        body = "print('omitted')\n" + ("sys.exit(7)" if failure == "nonzero" else "")
        install(body, compatible=failure != "incompatible")
    with pytest.raises(ReaderError, match=tool) as error:
        decode()
    assert "omitted" not in str(error.value)
    if failure == "nonzero":
        assert "7" in str(error.value)
    if tool == "iridium-sniffer" and failure == "missing":
        install("print('RAW: invented')")
        with pytest.raises(ReaderError, match="parser missing"):
            decode()


def test_space_sniffer_structured_ira_and_egc(channel, tmp_path):
    tool, install, decode, _ = channel
    if tool == "iridium-sniffer":
        install(
            "print('RAW: invented 0910.0000 1624500000 N:01.00-01.00 I:00000000000 100% 1.0 2 0011')"
        )
        parser = tmp_path / "parser.py"
        parser.write_text(
            f"#!{sys.executable}\n"
            "import sys, json\n"
            "kind = sys.argv[4]\n"
            "if kind == 'IridiumRAMessage':\n"
            "    print(json.dumps(dict(type=kind, timestamp=910, ra_sat=14, ra_cell=22, "
            "ra_int=4, ra_ts=1, ra_bc_sb=3, ra_lat=52.25, ra_lon=-1.5, ra_alt=7158.137, "
            "paging=[{'tmsi': 999}], payload='omitted')))\n"
        )
        parser.chmod(0o700)
        [(delay, check, fields)] = decode()
        assert delay == 0 and check == "IRA BCH and parity"
        assert fields["sv_id"] == 14
        assert fields["beam_id"] == 22
        assert fields["latitude"] == 52.25
        assert fields["longitude"] == -1.5
        assert fields["geocentric_radius_km"] == 7158.137
        assert "paging" not in fields and "payload" not in fields
    else:
        install(
            "import json\n"
            "rows = [\n"
            "  dict(source='inmarsat-sniffer', type='egc', satellite='AF1', descriptor='0xB1', "
            "service=4, priority=1, sat_id=1, sat_name='AOR-E', les_id=12, les_name='TEST', "
            "text='INVENTED SAFETYNET', lat=50.5, lon=-2.5),\n"
            "  dict(source='inmarsat-sniffer', type='bulletin', satellite='AF1', descriptor='0x7D', "
            "sat_id=1, sat_name='AOR-E', les_id=12, les_name='TEST', text='Bulletin Board: frame=42'),\n"
            "  dict(source='inmarsat-sniffer', type='egc', satellite='AF1', descriptor='0xB1', "
            "service=4, priority=1, mes_id=12345, text='addressed must drop'),\n"
            "]\n"
            "for row in rows:\n"
            "    print(json.dumps(row))\n"
        )
        rows = decode()
        assert len(rows) == 2
        egc_fields = rows[0][2]
        assert egc_fields["variant"] == "SafetyNET"
        assert egc_fields["satellite"] == "AF1"
        assert egc_fields["les_id"] == 12
        assert egc_fields["certainty"] == "measured"
        assert rows[1][2]["variant"] == "bulletin"
        assert all(
            check is None and not {"text", "content", "latitude", "longitude"} & fields.keys()
            for _, check, fields in rows
        )

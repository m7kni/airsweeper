"""The owner's private keyring of DMR access words. Every word, message and identity is invented.

The check values are fixed here and were computed apart from the reader, so that an encoder which
shares a mistake with it cannot hide that mistake.
"""

import json
import logging
import os
import runpy
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper import cli, dmr_keyring, harvest, listen_dmr
from airsweeper.harvest import bundles, cluster, decode, leases, move, planner, run, store
from airsweeper.synth import fourfsk
from airsweeper.synth.scene import mix, write_scene
from tests.test_telemetry import signals

pytest_plugins = ("tests.test_telemetry",)

WORD = "Invented-word_1"
VALUE = "f8a810e87cb8e6"  # what WORD stands for
OTHER = "0123456789abcd"
SALT = "5a" * 32
CENTRE = 440_000_000
CHANNEL = f"{CENTRE}:15000:packet-dmr"
# Three different CSBKs with a check under WORD.
WORD_BLOCKS = [
    (3, "99100c071655550000007df3"),
    (3, "b100123874cbb112d6870311"),
    (3, "bd00800200040c12d687d653"),
]
# Three different messages with a check under OTHER: CSBK, privacy header and data header.
OTHER_BLOCKS = [
    (3, "99100c07165555000000d340"),
    (0, "2110070102030474cbb17773"),
    (6, "434074cbb112d6878358b34d"),
]
OTHER_VOICE = [(1, "00104074cbb112d68777c231"), (2, "00000074cbb112d6876a5550")]


def _burst(kind, block):
    bits = np.unpackbits(np.frombuffer(bytes.fromhex(block), np.uint8))
    return fourfsk.dmr_data(kind, bits, fourfsk.BS_DATA, (1, 0, 0))


def _signal(blocks, seed=3):
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    slots = [idle, *(_burst(*block) for block in blocks), idle]
    rng = np.random.default_rng(seed)
    return fourfsk.dmr_iq(fourfsk.dmr_downlink(rng, slots, [idle] * len(slots)))


def _read(blocks, **options):
    return [fields for _, _, fields in listen_dmr.read(_signal(blocks), 48000, **options)[0]]


def _keyring(path, *entries, salt=SALT):
    tables = "".join(f"[[access]]\n{entry}\n" for entry in entries)
    path.write_text(f'salt = "{salt}"\n{tables}')
    path.chmod(0o600)
    return path


def _entry(label, secret, extra=""):
    name = "value" if len(secret) == 14 and "-" not in secret else "word"
    return f'label = "{label}"\n{name} = "{secret}"\n{extra}'


def _clear():
    dmr_keyring.load.cache_clear()
    decode.build.cache_clear()


@pytest.fixture
def use(tmp_path, monkeypatch):
    """Point the process at a keyring with these entries."""

    def set_up(*entries, **options):
        path = _keyring(tmp_path / "keyring.toml", *entries, **options)
        monkeypatch.setenv(dmr_keyring.VARIABLE, str(path))
        _clear()
        return path

    # The command sets the variable from config.toml itself. Setting it first makes the teardown
    # restore it even where it was unset.
    monkeypatch.setenv(dmr_keyring.VARIABLE, "")
    monkeypatch.delenv(dmr_keyring.VARIABLE)
    _clear()
    yield set_up
    _clear()


WRONG = [_entry(f"wrong {n}", f"Not-the-word-{n}") for n in range(15)]


def test_a_word_stands_for_the_value_a_radio_stores():
    # DSD-FME records this pair in a comment: the digest begins fffffffffedfff, and the radio held
    # the value two higher. That covers the carry over more than one octet, and the reversal.
    assert dmr_keyring.value_of("VluByDZhkPenguinkeeper").hex() == "01e0feffffffff"
    assert dmr_keyring.value_of(WORD).hex() == VALUE


@pytest.mark.parametrize("secret", [WORD, VALUE, VALUE.upper()])
def test_the_right_entry_among_wrong_ones_is_found_and_only_named_by_label(use, secret):
    unlabelled = _read(WORD_BLOCKS)
    assert [row["opcode"] for row in unlabelled] == [25, 49]
    assert all("access_label" not in row and row["access_restricted"] for row in unlabelled)
    use(*WRONG, _entry("lab repeater", secret))
    rows = _read(WORD_BLOCKS)
    assert [row["access_label"] for row in rows] == ["lab repeater"] * 3
    assert [row["opcode"] for row in rows] == [25, 49, 61]
    assert rows[0]["integrity"] == "DMR slot Golay and restricted access CRC-16"
    # The received frame and its masked check are decoded content, not key material.
    assert [row["frame_hex"] for row in rows] == [block for _, block in WORD_BLOCKS]


def test_without_the_right_entry_the_checks_fail_as_before(use):
    use(*WRONG)
    rows = _read(WORD_BLOCKS)
    assert [row["opcode"] for row in rows] == [25, 49]
    assert all("access_label" not in row and row["access_restricted"] for row in rows)


def test_two_different_messages_do_not_bind_an_entry(use):
    use(_entry("lab", WORD))
    rows = _read(WORD_BLOCKS[:2] * 3)
    assert len(rows) == 6 and all("access_label" not in row for row in rows)
    assert len(_read(WORD_BLOCKS)) == 3


def test_a_bound_entry_also_reads_voice_headers_and_every_kind_of_block(use):
    use(_entry("lab", OTHER))
    rows = _read([*OTHER_BLOCKS, *OTHER_VOICE])
    assert [row["type"] for row in rows] == [
        "CSBK",
        "privacy header",
        "packet header",
        "voice link header",
        "voice link terminator",
    ]
    assert {row["access_label"] for row in rows} == {"lab"}


def test_only_the_bound_entry_is_used_on_that_system(use):
    use(_entry("first", WORD), _entry("second", OTHER))
    # One message under the second word among three under the first.
    rows = _read([*WORD_BLOCKS, OTHER_BLOCKS[0]])
    assert [row.get("access_label") for row in rows] == ["first"] * 3 + [None]


def test_a_few_passes_among_many_failures_do_not_bind(use):
    use(_entry("lab", WORD))
    unread = [(3, "99100c0716555500000" + f"{n:05x}") for n in range(30)]
    rows = _read([*WORD_BLOCKS, *unread])
    assert len(rows) == 32 and all("access_label" not in row for row in rows)


@pytest.mark.parametrize(
    ("hz", "found"),
    [(CENTRE, 3), (439_000_000, 3), (438_999_999, 0), (441_000_001, 0), (None, 0)],
)
def test_an_entry_with_a_range_is_not_tried_outside_it(use, hz, found):
    use(_entry("lab", WORD, "range_mhz = [439.0, 441]"))
    assert sum("access_label" in row for row in _read(WORD_BLOCKS, hz=hz)) == found


def test_an_entry_for_a_network_binds_only_where_that_network_is_named(use):
    use(_entry("lab", WORD))
    named = _read(WORD_BLOCKS)[0]["network"]
    for network, found in ((named, 3), (named + 1, 0)):
        use(_entry("lab", WORD, f"network = {network}"))
        assert sum("access_label" in row for row in _read(WORD_BLOCKS)) == found
    # These messages name no system, so nothing shows that this is the network of the entry.
    rows = _read([*WORD_BLOCKS[1:], (3, "bd00800200040c12d688e51b")])
    assert all("access_label" not in row for row in rows)
    use(_entry("lab", WORD))
    assert len(_read([*WORD_BLOCKS[1:], (3, "bd00800200040c12d688e51b")])) == 3


def test_sixteen_entries_are_taken_and_a_seventeenth_is_refused(use):
    use(*WRONG, _entry("lab", WORD))
    assert len(dmr_keyring.load().entries) == 16
    use(*WRONG, _entry("lab", WORD), _entry("one more", OTHER))
    with pytest.raises(dmr_keyring.KeyringError, match="at most 16"):
        dmr_keyring.load()


@pytest.mark.parametrize(
    ("entry", "says"),
    [
        (_entry("a", "Sh0rt"), "wrong length"),
        (_entry("a", "Invented-word-that-is-far-too-long"), "wrong length"),
        ('label = "a"\nvalue = "0123456789abc"', "wrong length"),
        (_entry("a", "Invented word"), "wrong length"),
        (_entry("a", WORD + "!"), "wrong length"),
        (f'label = "a"\nvalue = "{VALUE}0"', "wrong length"),
        ('label = "a"', "either word or value"),
        (_entry("a", WORD, f'value = "{OTHER}"'), "either word or value"),
        (_entry(WORD, WORD), "must not contain"),
        (_entry(VALUE, WORD), "must not contain"),
        (_entry("a", WORD, "range_mhz = [441, 439]"), "range_mhz"),
        (_entry("a", WORD, 'network = "1"'), "network"),
        (_entry("a", WORD, f"{WORD} = 1"), "are known"),
        (_entry("a", WORD) + "\n[[access]]\n" + _entry("a", OTHER), "same label"),
        (f'label = "a"\nword = "{WORD}', "not valid TOML"),
    ],
)
def test_a_faulty_file_is_refused_without_showing_it(use, entry, says):
    use(entry)
    with pytest.raises(dmr_keyring.KeyringError, match=says) as raised:
        dmr_keyring.load()
    _holds_no_secret(str(raised.value))
    assert raised.value.__cause__ is None


@pytest.mark.parametrize(
    "label",
    [WORD, f"site {WORD}", VALUE.upper(), "Not-the-word-7"],
    ids=["word", "in", "value", "other"],
)
@pytest.mark.parametrize("last", [False, True], ids=["labelled first", "labelled last"])
def test_no_label_may_hold_any_entrys_word_or_value(use, label, last):
    entries = [_entry(label, OTHER), _entry("b", WORD), _entry("c", "Not-the-word-7")]
    use(*(entries[::-1] if last else entries))
    with pytest.raises(dmr_keyring.KeyringError, match="must not contain") as raised:
        dmr_keyring.load()
    assert str(3 if last else 1) in str(raised.value)
    assert label.casefold() not in str(raised.value).casefold()


@pytest.mark.parametrize("label", ["0f1e" * 8, "s " + "0F1E" * 8], ids=["salt", "in, other case"])
def test_no_label_may_hold_the_salt(use, label):
    use(_entry(label, WORD), salt="0f1e" * 8)
    with pytest.raises(dmr_keyring.KeyringError, match="entry 1: the label must not") as raised:
        dmr_keyring.load()
    assert "0f1e" not in str(raised.value).casefold()


@pytest.mark.parametrize("salt", ["", "abc", "zz" * 32])
def test_the_salt_is_needed(use, salt):
    use(_entry("lab", WORD), salt=salt)
    with pytest.raises(dmr_keyring.KeyringError, match="salt"):
        dmr_keyring.load()


def test_the_file_must_be_private_and_present(use, tmp_path, monkeypatch):
    path = use(_entry("lab", WORD))
    path.chmod(0o640)
    with pytest.raises(dmr_keyring.KeyringError, match="chmod 600"):
        dmr_keyring.load()
    path.chmod(0o600)
    link = tmp_path / "link.toml"
    link.symlink_to(path)
    monkeypatch.setenv(dmr_keyring.VARIABLE, str(link))
    with pytest.raises(dmr_keyring.KeyringError, match="link"):
        dmr_keyring.load()
    monkeypatch.setenv(dmr_keyring.VARIABLE, str(tmp_path / "absent"))
    with pytest.raises(dmr_keyring.KeyringError, match="missing"):
        dmr_keyring.load()


def test_doctor_reports_the_keyring_without_its_content(use, tmp_path, capsys, monkeypatch):
    path = _keyring(tmp_path / "keyring.toml", _entry("lab", WORD))
    (tmp_path / "config.toml").write_text(f'[dmr]\nkeyring_file = "{path}"\n')
    monkeypatch.setattr("airsweeper.sources.radios", lambda *a, **k: [])
    for mode, says in ((0o600, "DMR keyring entries: 1"), (0o644, "chmod 600")):
        path.chmod(mode)
        _clear()
        assert cli.main(["doctor", "--data", str(tmp_path)]) == 0
        out, err = capsys.readouterr()
        assert says in out
        _holds_no_secret(out + err)


def test_a_changed_word_changes_the_fingerprint_without_showing_it(use):
    plain = {name: decode.build(name) for name in ("packet-dmr", "listen-dmr", "packet-pocsag")}

    def prints(*entries, **options):
        use(*entries, **options)
        return dmr_keyring.load().fingerprint(), {name: decode.build(name) for name in plain}

    first, built = prints(_entry("lab", WORD))
    assert prints(_entry("lab", WORD)) == (first, built)
    second, changed = prints(_entry("lab", WORD + "x"))
    salted, _ = prints(_entry("lab", WORD), salt="a5" * 32)
    assert len({first, second, salted}) == 3
    for name in ("packet-dmr", "listen-dmr"):
        assert len({plain[name], built[name], changed[name]}) == 3
    assert built["packet-pocsag"] == plain["packet-pocsag"] == changed["packet-pocsag"]
    _holds_no_secret(first + second)


def _holds_no_secret(text):
    folded = text.casefold()
    for secret in (WORD, VALUE, OTHER, SALT):
        assert secret.casefold() not in folded
    # The octets themselves, however a dump writes them.
    assert bytes.fromhex(VALUE).decode("latin1").casefold() not in folded


def _recording(folder):
    iq = mix([], CENTRE, 48000, 8, np.random.default_rng(5), noise_rms=0.005)
    tx = _signal(WORD_BLOCKS)
    iq[48000 : 48000 + len(tx)] += 0.5 * tx
    write_scene(folder, "control", iq, CENTRE, 48000)
    return folder / "control.sigmf-meta"


def _rows(database):
    with closing(sqlite3.connect(database)) as db:
        return "\n".join(db.iterdump())


def test_the_harvest_reads_again_with_the_word_and_never_stores_it(use, tmp_path, capfd, caplog):
    use(_entry("lab repeater", WORD + "x"))
    source = _recording(tmp_path)
    data = tmp_path / "data"
    caplog.set_level(logging.DEBUG)
    channel = f"{CENTRE}:15000:packet-dmr"
    assert run(data, [source], [channel], 1, 0, False, False, retain=True)
    assert "lab repeater" not in _rows(data / "harvest.db")
    before = decode.build("packet-dmr")
    use(_entry("lab repeater", WORD))
    assert decode.build("packet-dmr") != before
    # The database holds another reader's results, so a plain run refuses as for any new reader.
    with pytest.raises(ValueError, match="different from the one"):
        run(data, [source], [channel], 1, 0, False, False, retain=True)
    assert cli.main(_backfill(data)) != 0
    assert cli.main([*_backfill(data), "--replace-keyring-results"]) == 0
    stored = _rows(data / "harvest.db")
    assert "lab repeater" in stored
    written = b"".join(p.read_bytes() for p in data.rglob("*") if p.is_file())
    out, err = capfd.readouterr()
    for text in (stored, written.decode("latin1"), out, err, caplog.text):
        _holds_no_secret(text)


def _backfill(data):
    return ["backfill", "--data", str(data), "--reader", "packet-dmr", "--apply"]


def _harvested(use, tmp_path, monkeypatch, word):
    """A sealed result of one recording, read with the word, or with no keyring."""
    _point(use, monkeypatch, word)
    source = _recording(tmp_path)
    data = tmp_path / "data"
    assert run(data, [source], [CHANNEL], 1, 0, False, False, retain=True)
    return source, data


def _point(use, monkeypatch, word):
    if word:
        use(_entry("lab", word))
    else:
        monkeypatch.delenv(dmr_keyring.VARIABLE, raising=False)
        _clear()


def _labelled(database):
    return _rows(database).count('"access_label"')


def _decide(source, data, *, rerun=(), keep=()):
    tools = {"runtime": {"python": "synthetic"}, "readers": {"packet-dmr": {}}}
    release = move.inventory("one", Path(harvest.__file__).parents[1], tools)
    entry = {"metadata": str(source), "channels": [CHANNEL]}
    with bundles.immutable(data / "harvest.db") as db:
        return move.decide(
            entry, db, release, release, rerun=set(rerun), keep=dict.fromkeys(keep, "checked")
        )["readers"]["packet-dmr"]["action"]


CASES = [
    (WORD, None, "missing here"),
    (WORD, OTHER, "different"),
    (None, WORD, "made without"),
]
CASE_IDS = ["no local file", "another keyring", "made without one"]


@pytest.mark.parametrize(("made", "here", "says"), CASES, ids=CASE_IDS)
def test_move_stops_before_it_judges_results_of_another_keyring(
    use, tmp_path, monkeypatch, made, here, says
):
    source, data = _harvested(use, tmp_path, monkeypatch, made)
    assert _decide(source, data) == "adopt"
    _point(use, monkeypatch, here)
    with pytest.raises(leases.PlanError, match=says) as raised:
        _decide(source, data)
    message = str(raised.value)
    assert "lab" not in message and str(tmp_path) not in message
    _holds_no_secret(message)
    # The operator can still decide, by naming the reader.
    assert _decide(source, data, rerun=["packet-dmr"]) == "rerun"
    assert _decide(source, data, keep=["packet-dmr"]) == "kept, not proved"


@pytest.mark.parametrize(("made", "here", "says"), CASES, ids=CASE_IDS)
def test_a_resumed_harvest_says_that_the_keyring_is_the_trouble(
    use, tmp_path, monkeypatch, made, here, says
):
    source, data = _harvested(use, tmp_path, monkeypatch, made)
    _point(use, monkeypatch, here)
    before = _rows(data / "harvest.db")
    with pytest.raises(ValueError, match=says):
        run(data, [source], [CHANNEL], 1, 0, False, False, retain=True)
    assert _rows(data / "harvest.db") == before


@pytest.mark.parametrize(("made", "here", "says"), CASES[:2], ids=CASE_IDS[:2])
def test_backfill_does_not_drop_rows_read_with_a_word_that_is_not_here(
    use, tmp_path, monkeypatch, capfd, made, here, says
):
    _, data = _harvested(use, tmp_path, monkeypatch, made)
    _point(use, monkeypatch, here)
    before = _rows(data / "harvest.db")
    assert _labelled(data / "harvest.db") == 3
    assert cli.main(_backfill(data)) != 0
    out, err = capfd.readouterr()
    assert says in err and "--replace-keyring-results" in err
    _holds_no_secret(out + err)
    assert _rows(data / "harvest.db") == before
    assert cli.main([*_backfill(data), "--replace-keyring-results"]) == 0
    assert _labelled(data / "harvest.db") == 0
    # Everything was replayed, so the old mark has gone with the rows.
    assert cli.main(_backfill(data)) == 0


def test_a_part_replay_keeps_the_mark_for_the_rows_it_left(use, tmp_path, monkeypatch):
    _, data = _harvested(use, tmp_path, monkeypatch, WORD)
    with closing(sqlite3.connect(data / "harvest.db")) as db, db:
        db.execute(
            "insert into intervals select path,hz,width,sample_offset+1000000000,meta,cut"
            " from intervals"
        )
    _point(use, monkeypatch, None)
    assert cli.main([*_backfill(data), "--replace-keyring-results"]) == 0
    assert cli.main(_backfill(data)) != 0


def test_backfill_adds_a_keyring_to_results_made_without_one(use, tmp_path, monkeypatch):
    _, data = _harvested(use, tmp_path, monkeypatch, None)
    _point(use, monkeypatch, WORD)
    assert cli.main(_backfill(data)) == 0
    assert _labelled(data / "harvest.db") == 3
    # The mark follows the replay, so a machine without the file now stops.
    _point(use, monkeypatch, None)
    assert cli.main(_backfill(data)) != 0
    assert _labelled(data / "harvest.db") == 3


def _approve(data, monkeypatch):
    """Make the stored reader build an approved earlier one, as a service upgrade does."""
    with closing(sqlite3.connect(data / "harvest.db")) as db:
        stored = db.execute("select json_extract(settings,'$.build') from work").fetchone()[0]
        last = db.execute("select max(id) from runs").fetchone()[0]
    history = [{"pin": "earlier", "through": last, "builds": {"packet-dmr": stored}}]
    (data / "launch.json").write_text(json.dumps({"sha256": "now", "history": history}))
    monkeypatch.setenv("AIRSWEEPER_HARVEST_PIN", "now")
    return history


@pytest.mark.parametrize(("made", "here", "says"), CASES, ids=CASE_IDS)
def test_an_approved_earlier_build_does_not_excuse_the_keyring(
    use, tmp_path, monkeypatch, made, here, says
):
    source, data = _harvested(use, tmp_path, monkeypatch, made)
    history = _approve(data, monkeypatch)
    _point(use, monkeypatch, here)
    before = _rows(data / "harvest.db")
    # The upgrade of a service, and then the harvest it runs.
    with pytest.raises(store.KeyringMismatch, match=says):
        store.compatible(data / "harvest.db", {"packet-dmr"}, history, previous_only=True)
    with pytest.raises(store.KeyringMismatch, match=says):
        run(data, [source], [CHANNEL], 1, 0, False, False, retain=True)
    assert _rows(data / "harvest.db") == before


def test_an_approved_earlier_build_is_accepted_with_the_same_keyring(use, tmp_path, monkeypatch):
    source, data = _harvested(use, tmp_path, monkeypatch, WORD)
    history = _approve(data, monkeypatch)
    store.compatible(data / "harvest.db", {"packet-dmr"}, history)
    assert run(data, [source], [CHANNEL], 1, 0, False, False, retain=True)


@pytest.mark.parametrize("extra", [[], ["--apply"]], ids=["preview", "apply"])
def test_backfill_says_what_is_wrong_with_the_keyring_file(
    use, tmp_path, monkeypatch, capfd, extra
):
    _, data = _harvested(use, tmp_path, monkeypatch, WORD)
    use(_entry("lab", WORD)).chmod(0o644)
    before = _rows(data / "harvest.db")
    command = ["backfill", "--data", str(data), "--reader", "packet-dmr", *extra]
    assert cli.main(command) != 0
    out, err = capfd.readouterr()
    assert "chmod 600" in err
    _holds_no_secret(out + err)
    assert _rows(data / "harvest.db") == before


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_move_says_what_is_wrong_with_the_keyring_file(use, monkeypatch):
    use(_entry("lab", WORD)).chmod(0o644)
    monkeypatch.setattr(cluster, "settings", lambda path: dmr_keyring.load())
    monkeypatch.setattr(sys, "argv", ["move", "index", "unused"])
    mask = os.umask(0o077)
    try:
        with pytest.raises(SystemExit) as stopped:
            runpy.run_module("airsweeper.harvest.move", run_name="__main__")
    finally:
        os.umask(mask)
    assert stopped.value.code == "the DMR keyring must be yours alone: chmod 600"


@pytest.mark.parametrize("where", ["node settings", "environment"])
def test_cluster_run_stops_on_a_faulty_keyring_before_it_claims(use, tmp_path, monkeypatch, where):
    path = use(_entry("lab", WORD))
    path.chmod(0o644)
    env = {}
    if where == "node settings":
        monkeypatch.delenv(dmr_keyring.VARIABLE)
        env = {dmr_keyring.VARIABLE: str(path)}
    source = _recording(tmp_path)
    plan = tmp_path / "plan"
    plan.write_text(
        json.dumps({"metadata": str(source), "channels": [CHANNEL], "memory_mib": 512}) + "\n"
    )
    cfg: dict[str, object] = dict.fromkeys(("workers", "budget_mib", "threads", "copy_slots"), 1)
    cfg |= {"floor_bytes": 0, "result_floor_bytes": 0, "lease_seconds": 5, "env": env}
    cfg |= {"node": "proof", "release": "one", "plan": str(plan), "dsn_file": str(tmp_path / "dsn")}
    cfg |= {"spool": str(tmp_path / "spool"), "results": str(tmp_path / "results")}
    node = tmp_path / "node.json"
    node.write_text(json.dumps(cfg))
    monkeypatch.setattr(cluster, "connect", lambda _: pytest.fail("reached the queue"))
    with pytest.raises(SystemExit) as stopped:
        cluster.main([str(node), "run"])
    assert stopped.value.code == "the DMR keyring must be yours alone: chmod 600"


def test_the_harvest_tries_a_ranged_entry_on_its_channel(use, tmp_path):
    use(_entry("lab", WORD, "range_mhz = [439.9, 440.1]"))
    source = _recording(tmp_path)
    data = tmp_path / "data"
    assert run(data, [source], [f"{CENTRE}:15000:packet-dmr"], 1, 0, False, False, retain=True)
    assert '"access_label":"lab"' in _rows(data / "harvest.db").replace(": ", ":")


def test_nodes_with_the_same_keyring_agree_on_the_fingerprint(use, tmp_path, monkeypatch):
    use(_entry("lab", WORD))
    first = decode.build("packet-dmr")
    (tmp_path / "node").mkdir()
    other = _keyring(tmp_path / "node" / "words.toml", _entry("lab", WORD))
    monkeypatch.setenv(dmr_keyring.VARIABLE, str(other))
    _clear()
    assert decode.build("packet-dmr") == first


def test_listen_reads_again_after_a_changed_word_and_stores_no_secret(use, tmp_path, capfd):
    source = _recording(tmp_path)
    database = tmp_path / "listen.db"
    args = ["listen", "440", "--data", str(tmp_path), "--in", str(source), "--mode", "dmr-data"]
    args += ["--database", str(database), "--save-data", "--out", str(tmp_path / "calls")]
    use(_entry("lab repeater", WORD + "x"))
    assert cli.main(args) == 0
    assert "lab repeater" not in _rows(database)
    use(_entry("lab repeater", WORD))
    assert cli.main(args) == 0
    assert "lab repeater" in _rows(database)
    out, err = capfd.readouterr()
    for text in (_rows(database), out, err):
        _holds_no_secret(text)


def test_a_broken_keyring_stops_listen_with_a_safe_message(use, tmp_path, capfd):
    path = use(_entry("lab", WORD))
    path.chmod(0o644)
    assert cli.main(["listen", "440", "--data", str(tmp_path), "--out", str(tmp_path / "o")]) != 0
    out, err = capfd.readouterr()
    assert "chmod 600" in out + err
    _holds_no_secret(out + err)
    assert os.environ[dmr_keyring.VARIABLE] == str(path)


def test_a_shared_plan_carries_no_word_and_no_path_to_it(use, tmp_path, capfd):
    path = use(_entry("lab", WORD))
    _recording(tmp_path)
    assert planner.main([str(tmp_path), "--channel", f"{CENTRE}:15000:packet-dmr"]) == 0
    out, err = capfd.readouterr()
    assert "packet-dmr" in out
    assert str(path) not in out and "lab" not in out
    _holds_no_secret(out + err)


def test_telemetry_and_its_errors_carry_no_word(receiver, use, tmp_path, capfd):
    path = use(_entry("lab repeater", WORD))
    source = _recording(tmp_path)
    args = ["listen", "440", "--data", str(tmp_path), "--in", str(source), "--mode", "dmr-data"]
    args += ["--database", str(tmp_path / "listen.db"), "--save-data"]
    args += ["--out", str(tmp_path / "calls")]
    assert cli.main(args) == 0
    path.chmod(0o644)
    _clear()
    assert cli.main(args) != 0
    logs, spans, metrics = signals(receiver)
    assert spans
    _holds_no_secret(f"{logs}{spans}{metrics}")
    _holds_no_secret("".join(capfd.readouterr()))

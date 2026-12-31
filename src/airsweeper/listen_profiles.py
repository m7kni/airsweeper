"""Label grouped calls in the private search copy, using the viewer's local audio gate."""

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

import numpy as np
import psycopg
from psycopg.rows import dict_row

from airsweeper import config
from airsweeper.listen.openvino_job import _root
from airsweeper.listen_speakers import Speakers
from airsweeper.listen_transcribe import EmptyAudio
from airsweeper.viewer import content, db, files, settings
from airsweeper.viewer.errors import Problem

# Use the same interval test for discovery, inference and the final locked check.
_REMEMBERED = """NOT EXISTS (SELECT FROM radio.voice_forgotten f WHERE f.recording=r.uid
    AND f.span && radio.voice_span(e.t,e.seconds,c.audio_seconds))"""


def allowed(policy, hz, protocol):
    """An exclusion from either operator interface wins."""
    return (
        policy["enabled"]
        and policy["configured"]
        and hz not in policy["exclude_hz"]
        and hz not in policy["blocked_hz"]
        and protocol not in policy["exclude_protocols"]
        and protocol not in policy["blocked_protocols"]
    )


def _calls(pg, group, policy, *, lock=False):
    # FOR SHARE on the monthly UNION view can leave the source row unlocked.
    # Calls always live in hot_event there, and in event on ordinary copies.
    event = "event"
    if lock and pg.execute("SELECT to_regclass('radio.hot_event') AS hot").fetchone()["hot"]:
        event = "hot_event"
    query = f"""SELECT e.id,e.event_key,r.uid,e.freq_hz,p.name,c.mp3,e.fields->>'source' AS source
    FROM radio.conversation_members m JOIN radio.{event} e ON e.id=m.call
    JOIN radio.call c ON c.event_id=e.id JOIN radio.protocol p ON p.id=e.protocol_id
    JOIN radio.recording r ON r.id=e.recording_id
    WHERE m.conversation=%s AND m.copy_of IS NULL AND NOT {content.ENCRYPTED}
    AND c.mp3 IS NOT NULL AND p.name=ANY(%s) AND {_REMEMBERED} ORDER BY m.ordinal"""
    if lock:
        query += " FOR SHARE OF m,e,c"
    rows = pg.execute(query, (group, list(files.AUDIBLE)))
    return [r for r in rows if allowed(policy, r["freq_hz"], r["name"])]


async def _analyse(pg, store, speakers, rows, revision, errors):
    measured = {}
    failed = set()
    for row in rows:
        if speakers.known(row["name"], row["source"]):
            continue
        # Stop before opening another call if the operator opted out mid-conversation.
        if pg.execute("SELECT revision FROM radio.voice_policy").fetchone()["revision"] != revision:
            return None
        try:
            audio = await store.audio(row["event_key"], row["uid"].hex)
        except Problem as error:
            code = error.body["error"]["code"]
            if code not in {"file_missing", "folder_missing", "file_unreadable", "file_changed"}:
                raise
            errors[code] += 1
            failed.add(row["id"])
            continue
        try:
            measured[row["id"]] = await asyncio.to_thread(speakers.measure, bytes(audio.data))
        except EmptyAudio, subprocess.CalledProcessError:
            errors["invalid_audio"] += 1
            failed.add(row["id"])
        finally:
            audio.space.free()
    # A turn, even an unknown one, marks a call complete. Leave failed inputs retryable.
    inputs = [
        (r["id"], r["name"], r["source"], None, "automatic", r["freq_hz"])
        for r in rows
        if r["id"] not in failed
    ]
    return list(speakers.segments(inputs, {}, measured=measured)), measured


def _match(pg, partition, vector, threshold):
    # Parameter binding keeps acoustic data out of SQL text. The protocol is a
    # conservative vocoder boundary: never compare even two similar modes.
    if vector.shape != (256,):
        raise ValueError("Expected a 256-dimensional WeSpeaker model")
    sample = json.dumps((vector / np.linalg.norm(vector)).tolist(), allow_nan=False)
    closest = pg.execute(
        """SELECT id,exemplar <=> %s::halfvec AS distance FROM radio.voice_profile
        WHERE freq_hz=%s AND protocol=%s AND model=%s
        ORDER BY exemplar <=> %s::halfvec LIMIT 2""",
        (sample, *partition, sample),
    ).fetchall()
    if closest and 1 - closest[0]["distance"] >= threshold:
        if len(closest) > 1 and closest[1]["distance"] - closest[0]["distance"] < 0.1:
            return None
        return closest[0]["id"]
    return pg.execute(
        """INSERT INTO radio.voice_profile(freq_hz,protocol,model,exemplar)
        VALUES(%s,%s,%s,%s::halfvec) RETURNING id""",
        (*partition, sample),
    ).fetchone()["id"]


def _profiles(pg, speakers, rows, turns, measured):
    # Exclusion changes must not split an existing profile on a different channel.
    weights = json.dumps([speakers.model, speakers.version, speakers.ten_vad])
    model = hashlib.sha256(weights.encode()).hexdigest()
    channels = {r["id"]: (r["freq_hz"], r["name"], model) for r in rows}
    vectors = {
        (call, start): vector
        for call, spans in measured.items()
        for start, _, vector in spans or []
    }
    matches = {}
    short = []
    context = {}
    for number, turn in enumerate(turns):
        if turn.method != "audio" or turn.start is None or turn.end is None:
            continue
        partition = channels[turn.call]
        key = partition, turn.label
        # 2.5 seconds in one TEN VAD region. Padding and pauses never count.
        if turn.end - turn.start < 40000:
            short.append((number, key))
            continue
        profile = _match(pg, partition, vectors[turn.call, turn.start], speakers.threshold)
        matches[number] = profile
        context.setdefault(key, set()).add(profile)
    # A short acknowledgement can inherit an unambiguous local label, never seed a profile.
    for number, key in short:
        candidates = context.get(key, set())
        if len(candidates) == 1:
            matches[number] = next(iter(candidates))
    return matches


def _save(pg, group, model, turns, profiles):
    for number, turn in enumerate(turns):
        if not number or turns[number - 1].call != turn.call:
            pg.execute("DELETE FROM radio.voice_turn WHERE event_id=%s", (turn.call,))
        pg.execute(
            """INSERT INTO radio.voice_turn(event_id,ordinal,conversation,model,label,first_sample,stop_sample,profile)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                turn.call,
                number,
                group,
                model,
                turn.label,
                turn.start,
                turn.end,
                profiles.get(number),
            ),
        )


async def sync(pg, store, speakers):
    """Recompute changed conversations. Do not hold locks during inference."""
    if speakers.model and not speakers.ten_vad:
        raise ValueError("A local TEN VAD model is required")
    model = hashlib.sha256(speakers.profile.encode()).hexdigest()
    with pg.transaction():
        policy = pg.execute("SELECT * FROM radio.voice_policy FOR UPDATE").fetchone()
        if (policy["configured"], policy["blocked_hz"], policy["blocked_protocols"]) != (
            bool(speakers.model),
            sorted(speakers.exclude_hz),
            sorted(speakers.exclude_protocols),
        ):
            policy = pg.execute(
                """UPDATE radio.voice_policy SET revision=revision+1,
                configured=%s,blocked_hz=%s,blocked_protocols=%s RETURNING *""",
                (
                    bool(speakers.model),
                    sorted(speakers.exclude_hz),
                    sorted(speakers.exclude_protocols),
                ),
            ).fetchone()
    if not speakers.model or not policy["enabled"]:
        return {"turns": 0}
    groups = pg.execute(
        f"""SELECT DISTINCT m.conversation FROM radio.conversation_members m
        JOIN radio.event e ON e.id=m.call AND e.kind='call' JOIN radio.call c ON c.event_id=e.id
        JOIN radio.protocol p ON p.id=e.protocol_id
        JOIN radio.recording r ON r.id=e.recording_id
        WHERE m.copy_of IS NULL AND NOT {content.ENCRYPTED} AND c.mp3 IS NOT NULL
        AND {_REMEMBERED}
        AND p.name=ANY(%s) AND e.freq_hz<>ALL(%s) AND p.name<>ALL(%s)
        AND NOT EXISTS (SELECT FROM radio.voice_turn t
          WHERE t.event_id=m.call AND t.conversation=m.conversation AND t.model=%s)
        ORDER BY m.conversation""",
        (
            list(files.AUDIBLE),
            policy["exclude_hz"] + policy["blocked_hz"],
            policy["exclude_protocols"] + policy["blocked_protocols"],
            model,
        ),
    )
    saved = 0
    errors = Counter()
    for item in groups:
        group = item["conversation"]
        rows = _calls(pg, group, policy)
        if not rows:
            continue
        result = await _analyse(pg, store, speakers, rows, policy["revision"], errors)
        if result is None:
            break
        turns, measured = result
        with pg.transaction():
            current = pg.execute("SELECT revision FROM radio.voice_policy FOR UPDATE").fetchone()
            if current["revision"] != policy["revision"]:
                break
            if rows != _calls(pg, group, policy, lock=True):
                continue
            profiles = _profiles(pg, speakers, rows, turns, measured)
            _save(pg, group, model, turns, profiles)
            saved += len(turns)
    return {"turns": saved, "errors": errors} if errors else {"turns": saved}


async def _run(args):
    speakers = Speakers(**tomllib.loads(args.config.read_text())["speakers"])
    cfg = settings.resolve(
        config.Viewer(read_dsn_file=args.dsn_file, roots=config.FileRoots(*args.root)), Path.cwd()
    )
    with psycopg.Connection[dict].connect(
        cfg.read_dsn, autocommit=True, connect_timeout=5, row_factory=dict_row
    ) as pg:
        pg.execute("SET lock_timeout='5s'")
        # A filtered HNSW search may need to walk past other channels' nearer neighbours.
        pg.execute("SET hnsw.iterative_scan='strict_order'")
        pool = db.Database(cfg.read_dsn)
        store = files.Files(cfg, pool)
        await pool.open()
        try:
            return await sync(pg, store, speakers)
        finally:
            await store.close()
            await pool.close()


def command(argv):
    """Run a local pass. Report only the turn count or an error class."""
    parser = argparse.ArgumentParser(prog="airsweeper listen speakers")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--dsn-file", required=True)
    parser.add_argument("--root", type=_root, action="append", default=[])
    args = parser.parse_args(argv)
    if len(args.root) > 2:
        parser.error("Give at most two audio roots")
    try:
        report = asyncio.run(_run(args))
        print(json.dumps(report))
        if report.get("errors"):
            return 1
    except (
        psycopg.Error,
        Problem,
        ValueError,
        TypeError,
        KeyError,
        OSError,
        ImportError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
        print(f"Speaker comparison stopped ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0

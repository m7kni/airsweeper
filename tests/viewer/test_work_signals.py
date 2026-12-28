"""Observe a spawned viewer worker through a loopback OTLP receiver and a refused webhook."""

import multiprocessing
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing.connection import wait
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from airsweeper import telemetry
from airsweeper.viewer import webhook, worker
from airsweeper.viewer.edits import bulk, store
from tests.test_telemetry import receiver, signals
from tests.viewer.test_edits import World, nine, world
from tests.viewer.test_files import _shop, cleaner

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["cleaner", "receiver", "world"]


def _until(condition: Callable[[], bool], expected: str) -> None:
    end = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < end, expected
        time.sleep(0.05)


def _attrs(point: Any) -> dict:
    return {kv.key: getattr(kv.value, kv.value.WhichOneof("value")) for kv in point.attributes}


def _value(seen: list, name: str, **labels: str) -> int | float:
    for metric in reversed(signals(list(seen))[2]):
        if metric.name == f"viewer.{name}":
            for point in getattr(metric, metric.WhichOneof("data")).data_points:
                if _attrs(point) == labels:
                    if metric.HasField("histogram"):
                        return point.count
                    return getattr(point, point.WhichOneof("value"))
    return -1


def _prepare(world: World) -> None:
    nine(world)
    # A step that fails, a digest already due, and a job that loses one transaction.
    # The sequence counts even rolled-back attempts; the final attempt waits for SIGTERM.
    world.pg.execute("""
        INSERT INTO viewer.follow(id,name,filters,revision,alert_on,alert,unread,pending)
        VALUES(gen_random_uuid(),'Example','{}',gen_random_uuid(),true,
            '{"when":"word","word":"lantern"}','{"count":2,"items":[]}',2);
        ALTER TABLE viewer.alert_delivery ADD CONSTRAINT example_enqueue CHECK (count<>3);
        CREATE FUNCTION viewer_derived.example_bad_refresh() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'marked-exception-fixture'; END; $$;
        CREATE TRIGGER example_bad_refresh BEFORE INSERT OR UPDATE ON viewer_derived.loaded
        FOR EACH ROW WHEN (NEW.step='parties' AND NEW.retry IS NULL)
        EXECUTE FUNCTION viewer_derived.example_bad_refresh();
        CREATE SEQUENCE viewer.example_attempt;
        GRANT USAGE ON SEQUENCE viewer.example_attempt TO example_edit;
        CREATE FUNCTION viewer.example_job() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='INSERT' THEN
                NEW.spec=NEW.spec||'{"example":"marked-spec-fixture"}'::jsonb;
            ELSIF NEW.state='done' THEN
                CASE nextval('viewer.example_attempt')
                    WHEN 1 THEN RAISE EXCEPTION 'marked-exception-fixture' USING ERRCODE='08000';
                    WHEN 3 THEN PERFORM pg_advisory_xact_lock(746201);
                    ELSE NULL;
                END CASE;
                NEW.result='{"example":"marked-result-fixture"}'::jsonb;
            END IF;
            RETURN NEW;
        END; $$;
        CREATE TRIGGER example_job BEFORE INSERT OR UPDATE ON viewer.job
        FOR EACH ROW EXECUTE FUNCTION viewer.example_job();
    """)


@pytest.fixture
def work_receiver(receiver: list, monkeypatch: pytest.MonkeyPatch) -> list:
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment.name=synthetic")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    for prefix in ("OTLP", "OTLP_TRACES", "OTLP_LOGS", "OTLP_METRICS"):
        for suffix in ("HEADERS", "COMPRESSION"):
            monkeypatch.delenv(f"OTEL_EXPORTER_{prefix}_{suffix}", raising=False)
    return receiver


def test_worker_signals(world: World, work_receiver: list, monkeypatch: pytest.MonkeyPatch) -> None:
    receiver = work_receiver
    monkeypatch.setenv("OTEL_BSP_SCHEDULE_DELAY", "600000")  # spans must arrive on shutdown
    requests = []

    refused, accepted = "/marked-webhook-refused", "/marked-webhook-accepted"

    class Listener(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            self.send_response(403 if self.path == refused else 204)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    async def submit(conn) -> None:
        selection, _ = await bulk.freeze(conn, "e.freq_hz=100000")
        await bulk.start(conn, store.Edit("favourite", True), selection)

    _prepare(world)
    with ThreadingHTTPServer(("127.0.0.1", 0), Listener) as listener:
        thread = Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        address = f"http://127.0.0.1:{listener.server_port}"
        settings = replace(
            world.settings,
            alert_webhook=address + refused,
            alert_targets=(webhook.Listener(address + accepted),),
        )
        others = set(multiprocessing.active_children())
        try:
            with worker.beside(settings):
                (first,) = set(multiprocessing.active_children()) - others
                _until(
                    lambda: _value(receiver, "alert.digests", outcome="failed") == 1,
                    "refused digest not exported",
                )
                _until(
                    lambda: _value(receiver, "alert.digests", outcome="sent") == 1,
                    "accepted digest not exported",
                )
                _until(
                    lambda: _value(receiver, "refresh.set_aside") == 1,
                    "failed recording was not counted as set aside",
                )
                assert _value(receiver, "refresh.step.failures", step="parties") == 1
                assert (
                    _value(receiver, "refresh.step.duration", step="parties", outcome="failed") == 1
                )
                assert _value(receiver, "queue.waiting", lane="quick") == 0
                assert _value(receiver, "queue.oldest", lane="slow") == 0
                assert not signals(list(receiver))[1], "an idle job lane exported traces"
                assert world.pg.execute("SELECT pending FROM viewer.follow").fetchone() == (0,)
                assert world.pg.execute("""SELECT count,failures,due>now(),token IS NULL
                    FROM viewer.alert_delivery""").fetchall() == [(2, 1, True, True)]
                # Fix the retry deadline for the restart check. Refusal is a handled retry,
                # not a tick error. The next, rejected enqueue exercises a real tick failure.
                world.pg.execute("UPDATE viewer.alert_delivery SET due=now()+interval '1 hour'")
                world.pg.execute("UPDATE viewer.follow SET pending=3")

                first.kill()
                _until(lambda: _value(receiver, "worker.restarts") == 1, "restart not exported")
                (second,) = set(multiprocessing.active_children()) - others - {first}
                _until(
                    lambda: (
                        _value(
                            receiver,
                            "tick.outcomes",
                            tick="refresh.alerts.notify",
                            outcome="failed",
                        )
                        == 1
                    ),
                    "failed enqueue tick not exported",
                )
                assert world.pg.execute("SELECT pending FROM viewer.follow").fetchone() == (3,)
                world.run(submit)
                _until(
                    lambda: (
                        world.pg.execute("SELECT state FROM viewer.job").fetchone() == ("done",)
                    ),
                    "retried job did not finish",
                )
                _until(
                    lambda: (
                        _value(receiver, "job.outcomes", kind="edit", lane="quick", outcome="retry")
                        == 1
                    ),
                    "job retry not exported",
                )
                with world.pg.transaction():
                    world.pg.execute("SELECT pg_advisory_xact_lock(746201)")
                    world.run(submit)
                    _until(
                        lambda: (
                            world.pg.execute("""SELECT EXISTS(SELECT FROM pg_locks
                            WHERE locktype='advisory' AND objid=746201 AND NOT granted)""").fetchone()
                            == (True,)
                        ),
                        "the final job did not start before SIGTERM",
                    )
                    second.terminate()
                assert wait([second.sentinel], timeout=20), "worker did not drain on SIGTERM"
                _until(lambda: second.exitcode is not None, "SIGTERM exit status unavailable")
                assert second.exitcode == 0
        finally:
            listener.shutdown()
            thread.join(2)
    assert sorted(requests) == sorted((refused, accepted)), (
        "each destination must receive one attempt before any retry"
    )

    _, spans, _ = signals(list(receiver))
    assert [span.name for span in spans] == ["viewer.job", "viewer.job"]
    retried, last = spans
    assert [event.name for event in retried.events] == ["retry"]
    assert _attrs(retried.events[0])["tries"] == 2
    for span, retries in [(retried, 1), (last, 0)]:
        assert not span.parent_span_id, "one independent trace per claim"
        assert _attrs(span) == {
            "kind": "edit",
            "lane": "quick",
            "outcome": "done",
            "tries": 1,
            "retries": retries,
            "progress": 9,
            "total": 9,
        }
    assert retried.trace_id != last.trace_id
    labels = {"kind": "edit", "lane": "quick", "outcome": "done"}
    assert _value(receiver, "job.outcomes", **labels) == 2
    assert _value(receiver, "job.duration", **labels) == 2
    for _, raw in receiver:
        for marker in (b"marked-spec", b"marked-exception", b"marked-result", b"marked-webhook"):
            assert marker not in raw


def test_cleaner_signal(
    postgres, tmp_path: Path, caplog: pytest.LogCaptureFixture, cleaner: str, work_receiver: list
) -> None:
    (tmp_path / "python").write_text(
        f'#!{sys.executable}\nimport sys\nsys.stderr.write("marked-cleaner-fixture")\nsys.exit(23)\n'
    )
    for shop in _shop(postgres, tmp_path, caplog, cleaner):
        key = shop.call(shop.sealed(1), "marine-fm")
        assert shop.clean(key).json()["error"]["code"] == "cleaning_failed"
    telemetry.shutdown()
    logs, _, _ = signals(list(work_receiver))
    [child] = [record for record in logs if record.event_name == "radio.child"]
    fields = _attrs(child)
    assert fields["radio.command"] == "python"
    assert fields["radio.exit_code"] == 23
    assert fields["radio.duration"] > 0
    assert all(b"marked-cleaner-fixture" not in raw for _, raw in work_receiver)

"""Read bounded jobs and controls without changing the original job list contract."""

from airsweeper.viewer import jobs
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_job_controls_and_kept_exports(world: World) -> None:
    pending = world.run(lambda conn: jobs.add(conn, "edit", {"set": 1}, 7))
    [(stopping,)] = world.pg.execute(
        "INSERT INTO viewer.job(kind,spec,state,cancel) VALUES('edit','{}','running',true) RETURNING id"
    ).fetchall()
    names = ("kept", "expired", "removed")
    kept = {}
    for n, name in enumerate(names, 1):
        row = world.pg.execute(
            """INSERT INTO viewer.job(kind,spec,state,total,progress,finished,result)
            VALUES('export','{}','done',%s,%s,now()-%s*interval '1 hour',
                jsonb_build_object('expired',%s)) RETURNING id""",
            (n, n, 25 if name == "expired" else 1, name == "removed"),
        ).fetchone()
        assert row
        kept[name] = str(row[0])
    client = world.browser()
    path = "/api/v1/jobs"
    original = client.get(path).json()
    assert original.keys() == {"jobs"}
    with_controls = client.get(path, params={"controls": "1"}).json()
    assert with_controls.get("writable") is True, "Job list does not advertise controls"
    [control] = with_controls["actions"]
    assert control["id"] == str(pending) and control["action"] == "pause"
    by_id = {row["id"]: row for row in with_controls["jobs"]}
    assert by_id[str(pending)]["total"] == 7
    assert [row["id"] for row in with_controls["jobs"] if row.get("cancellable")] == [str(pending)]
    assert by_id[str(stopping)]["state"] == "running"
    assert by_id[kept["kept"]]["file"] == f"/api/v1/exports/{kept['kept']}/file"
    assert all("file" not in by_id[kept[name]] for name in ("expired", "removed"))
    assert [
        {k: v for k, v in row.items() if k not in ("file", "cancellable")}
        for row in with_controls["jobs"]
    ] == original["jobs"]
    reply = client.post(f"{path}/{pending}/cancel", json={})
    assert reply.is_success and reply.json()["state"] == "cancelled"
    after = client.get(path, params={"controls": "1"}).json()
    assert not after["actions"] and not any(row.get("cancellable") for row in after["jobs"])

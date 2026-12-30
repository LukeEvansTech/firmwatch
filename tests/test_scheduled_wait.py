"""A scheduled check that finds another one going waits for it; one started by hand does not."""

import datetime as dt
import threading

from fastapi.testclient import TestClient
from fieldkit import runs
from firmwatch import web
from test_app import BASE, bmc, env

__all__ = ["env"]  # the fixture, used by name


def test_a_scheduled_check_waits_for_the_lock_and_run_now_is_refused_at_once(env, monkeypatch):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    jobs = {}
    far = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)  # the wait is a part of this
    monkeypatch.setattr(runs, "EVERY", 0.02)
    monkeypatch.setattr(web.scheduler, "next_time", lambda *_: far)
    monkeypatch.setattr(web.scheduler, "start", lambda _e, _tz, job, name: jobs.update({name: job}))
    monkeypatch.setattr(web.scheduler, "missed", lambda *_: False)
    client = TestClient(web.create_app(s, db, start_scheduler=True), base_url=BASE)
    due = threading.Thread(target=jobs["check"], daemon=True)
    with runs.only(db) as mine:
        assert mine
        due.start()
        due.join(0.5)
        assert due.is_alive()  # refused, and still waiting
        pressed = client.post("/runs/now", follow_redirects=False)
        assert pressed.headers["location"] == "/runs?run=busy"
        assert not db.all("SELECT * FROM runs")
    due.join(10)
    assert not due.is_alive()
    rows = [(r["trigger"], r["status"]) for r in db.all("SELECT * FROM runs")]
    assert rows == [("schedule", "success")]

"""Installed versions are read again between checks. Every device and product here is invented."""

# pylint: disable=redefined-outer-name  # pytest fixtures

from fieldkit import runs
from firmwatch import status, sweep, web
from firmwatch.web import create_app
from test_app import bmc, env  # noqa: F401  # pylint: disable=unused-import


def test_an_update_shows_before_the_next_check_and_records_no_run(env):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"], state["installed"]["fw_info"] = "1.1", {"node-a": "1.0"}
    sweep.run(db, s)
    assert status.products(db)[0].state == "behind"
    ran = db.one("SELECT COUNT(*) AS n FROM runs")["n"]
    state["latest"]["Board X BMC"] = ValueError("the vendor must not be asked")
    state["installed"]["fw_info"] = {"node-a": "1.1"}
    with runs.only(db) as mine:  # a check in progress does not hold it up
        assert mine
        sweep.refresh_installed(db, s)
    assert status.products(db)[0].state == "current"
    del state["installed"]["fw_info"]  # Prometheus stops answering: the last reading stays
    sweep.refresh_installed(db, s)
    [p] = status.products(db)
    assert [d.installed for d in p.devices] == ["1.1"] and p.row["devices_error"]
    assert db.one("SELECT COUNT(*) AS n FROM runs")["n"] == ran and state["pushed"] == []


def test_the_app_schedules_the_check_and_the_installed_read(env, monkeypatch):  # noqa: F811
    s, db, _ = env
    jobs = {}
    monkeypatch.setattr(
        web.scheduler, "start", lambda expr, tz, job, name: jobs.update({name: expr})
    )
    create_app(s, db, start_scheduler=True)
    assert jobs == {"check": "0 6 * * *", "installed versions": "*/15 * * * *"}

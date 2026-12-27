"""Installed versions are read again between checks. Every device and product here is invented."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import threading

import pytest
from fieldkit import net, runs
from firmwatch import db as store
from firmwatch import installed, status, sweep, web
from firmwatch.web import create_app
from test_app import bmc, env, product  # noqa: F401  # pylint: disable=unused-import

READ = installed.read  # the real one: ``env`` replaces it


def test_the_first_vendor_read_is_a_baseline_even_if_the_query_failed(env):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s)
    [p] = status.products(db)
    assert p.row["devices_error"] and p.row["alerted"] == "1.0"
    state["installed"]["fw_info"] = {"node-a": "0.9"}
    sweep.run(db, s)
    assert state["pushed"] == []


@pytest.mark.parametrize("bad", ["undefined", "bad value", "conflict"])
def test_an_incomplete_fleet_keeps_the_release_due_until_recovery(
    env, monkeypatch, bad  # noqa: F811
):
    s, db, state = env
    bmc(db)
    series = [{"node": "node-a", "bmc_version": "1.0"}, {"node": "node-b", "bmc_version": "1.0"}]
    monkeypatch.setattr(installed, "read", READ)
    monkeypatch.setattr(installed, "_series", lambda *_a: series)
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s)

    state["latest"]["Board X BMC"] = "2.0"
    series[0]["bmc_version"] = "2.0"
    if bad == "conflict":
        series.append({"node": "node-b", "bmc_version": "2.0"})
    else:
        series[1]["bmc_version"] = bad
    run_id = sweep.run(db, s)
    [p] = status.products(db)
    run = db.one("SELECT status, alerts FROM runs WHERE id = ?", run_id)
    assert run["status"] == "partial"
    assert run["alerts"] == "1 release waiting for installed versions"
    assert [(d.name, d.installed) for d in p.devices] == [("node-a", "1.0"), ("node-b", "1.0")]
    assert p.row["devices_error"] and p.row["alerted"] == "1.0"
    assert state["pushed"] == []

    del series[2:]
    series[1]["bmc_version"] = "1.0"
    sweep.run(db, s)
    [p] = status.products(db)
    assert p.row["devices_error"] is None and p.row["alerted"] == "2.0"
    assert [d.name for d in p.behind] == ["node-b"]
    assert state["pushed"] == ["New firmware: Board X BMC"]


@pytest.mark.parametrize(
    "incomplete",
    [
        None,
        {"v": "1.0"},
        {"node": " ", "v": "1.0"},
        {"node": "node-b"},
        {"node": "node-b", "v": ""},
        {"node": "node-b", "v": " UnKnown "},
    ],
)
def test_every_series_needs_both_labels(monkeypatch, incomplete):
    series = [{"node": "node-a", "v": "2.0"}, incomplete]
    monkeypatch.setattr(installed, "_series", lambda *_a: series)
    with pytest.raises(installed.IncompleteFleet, match="label"):
        installed.read("http://prometheus.example.test", "q", "node", "v")


@pytest.mark.parametrize("first, second", [("1.0", "2.0"), ("2.0", "1.0")])
def test_conflicting_versions_fail_in_either_order(monkeypatch, first, second):
    series = [{"node": "node-a", "v": first}, {"node": "node-a", "v": second}]
    monkeypatch.setattr(installed, "_series", lambda *_a: series)
    with pytest.raises(ValueError, match="conflicting versions"):
        installed.read("http://prometheus.example.test", "q", "node", "v")


def test_duplicate_series_that_agree_count_as_one_device(monkeypatch):
    series = [{"node": "node-a", "v": "1.0", "replica": r} for r in ("a", "b")]
    monkeypatch.setattr(installed, "_series", lambda *_a: series)
    assert installed.read("http://prometheus.example.test", "q", "node", "v") == {"node-a": "1.0"}


def test_a_partial_answer_only_defers_its_own_product(env, monkeypatch):  # noqa: F811
    s, db, state = env
    bmc(db)
    store.add(
        db,
        product(
            name="Gateway",
            url="https://vendor.example/g",
            reader="pattern",
            pattern=r"[0-9.]+",
            installed="1.0",
        ),
    )
    monkeypatch.setattr(installed, "read", READ)
    series = [{"node": "node-a", "bmc_version": "unknown"}]
    monkeypatch.setattr(installed, "_series", lambda *_a: series)
    for v in ("1.0", "2.0"):
        state["latest"].update({"Board X BMC": v, "Gateway": v})
        sweep.run(db, s)
    board, gateway = status.products(db)
    assert board.row["alerted"] == "1.0" and gateway.row["alerted"] == "2.0"
    assert state["pushed"] == ["New firmware: Gateway"]


def test_an_outage_still_announces_the_release(env, monkeypatch):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    sweep.run(db, s)

    def unavailable(*_args):
        raise ValueError("no answer")

    state["latest"]["Board X BMC"] = "2.0"
    monkeypatch.setattr(installed, "read", READ)
    monkeypatch.setattr(installed, "_series", unavailable)
    sweep.run(db, s)
    [p] = status.products(db)
    assert p.row["devices_error"] and p.row["alerted"] == "2.0"
    assert state["pushed"] == ["New firmware: Board X BMC"]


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


def test_two_reads_at_once_keep_the_later_answer(env, monkeypatch):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"], state["installed"]["fw_info"] = "1.1", {"node-a": "1.0"}
    sweep.run(db, s)
    asked, answer = threading.Event(), threading.Event()
    replies = iter(["1.0", "1.1"])

    def slow(*_a):
        version = next(replies)  # what the device ran when it was asked
        if version == "1.0":
            asked.set()
            answer.wait(10)
        return {"node-a": version}

    monkeypatch.setattr(sweep.installed, "read", slow)
    first = threading.Thread(target=sweep.refresh_installed, args=(db, s))
    second = threading.Thread(target=sweep.refresh_installed, args=(db, s))
    first.start()
    assert asked.wait(10)
    second.start()
    second.join(0.5)  # it waits for the first instead of being overwritten by it
    assert second.is_alive()
    answer.set()
    first.join(10)
    second.join(10)
    assert status.products(db)[0].state == "current"


def test_a_read_that_never_got_its_turn_is_a_failed_one(env, monkeypatch):  # noqa: F811
    s, db, state = env
    product = bmc(db)
    state["latest"]["Board X BMC"], state["installed"]["fw_info"] = "1.0", {"node-a": "1.0"}
    sweep.run(db, s)
    assert status.products(db)[0].state == "current"
    monkeypatch.setattr(sweep.installed, "DEADLINE", -30)  # do not wait
    with runs.only(db, f"installed-{product}") as mine:
        assert mine
        sweep.refresh_installed(db, s)
    assert (
        status.products(db)[0].state != "current"
    )  # never up to date on a reading it could not renew


@pytest.mark.parametrize("fails", [False, True])
def test_a_slow_read_never_lands_on_a_product_that_took_the_same_id(
    env, monkeypatch, fails  # noqa: F811
):
    s, db, _ = env
    old = bmc(db)

    def replaced(*_a):
        with db.tx() as c:
            c.execute("DELETE FROM products WHERE id = ?", (old,))
        assert bmc(db) == old
        if fails:
            raise ValueError("no answer")
        return {"node-old": "1.0"}

    monkeypatch.setattr(sweep.installed, "read", replaced)
    sweep.refresh_installed(db, s)
    [p] = status.products(db)
    assert not p.devices and p.row["devices_error"] is None and p.row["devices_read"] is None


def test_a_prometheus_failure_never_names_its_address(monkeypatch):
    def refused(*_a, **_k):
        e = net.RequestError("GET prometheus.example.test: HTTP 400")
        e.status = 400
        raise e

    monkeypatch.setattr(installed.net, "request", refused)
    with pytest.raises(ValueError) as told:
        installed.read("http://prometheus.example.test:9090", "q", "node", "version")
    assert sweep.reason(told.value) == "Prometheus could not be read (HTTP 400)"


def test_a_new_query_for_the_prometheus_reader_is_a_baseline(env, monkeypatch):  # noqa: F811
    s, db, state = env
    pid = store.add(
        db,
        product(
            name="Fan controllers",
            reader="prometheus",
            query="fans",
            device_label="node",
            version_label="version",
        ),
    )
    latest = {"fans": "1.0", "pumps": "9.0"}
    monkeypatch.setattr(sweep.installed, "latest", lambda _url, query, _scheme: latest[query])
    state["installed"] = {"fans": {"node-a": "1.0"}, "pumps": {"node-a": "8.0"}}
    sweep.run(db, s)
    store.change(db, pid, 1, {"query": "pumps"})
    assert db.one("SELECT latest FROM products")["latest"] is None
    sweep.run(db, s)
    assert state["pushed"] == []
    latest["pumps"] = "9.1"
    sweep.run(db, s)
    assert state["pushed"] == ["New firmware: Fan controllers"]

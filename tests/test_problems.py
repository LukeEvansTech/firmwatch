"""The alerts about the check itself: it crashed, it read no vendor, or its mail failed; and a
release skipped before its alert went."""

from fastapi.testclient import TestClient
from fieldkit import runs
from firmwatch import config
from firmwatch import db as store
from firmwatch import sweep
from firmwatch.web import create_app
from test_app import BASE, bmc, env, product  # noqa: F401  # pylint: disable=unused-import


def test_a_crashed_check_says_so_at_once_and_is_in_the_metrics(env, monkeypatch):  # noqa: F811
    s, db, state = env
    bmc(db)

    def broken(*_a, **_k):
        raise RuntimeError("secret detail that must not be sent")

    monkeypatch.setattr(sweep, "_installed", broken)
    sent = []
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: sent.append((a, k)) or "sent")
    sweep.run(db, s, notify_on=False)  # a quiet check stays quiet
    assert not sent
    run_id = sweep.run(db, s)
    assert db.one("SELECT status FROM runs WHERE id = ?", run_id)["status"] == "failed"
    assert len(sent) == 1
    args, kwargs = sent[0]
    assert args[1:3] == ("Problem: the check crashed", "RuntimeError")
    assert args[3].endswith("/runs") and kwargs["collapse"] == "check-crashed"
    body = TestClient(create_app(s, db), base_url=BASE).get("/metrics").text
    assert 'fieldkit_run_last_status{status="failed"} 1' in body
    assert "fieldkit_run_last_failure_timestamp_seconds" in body
    assert state["pushed"] == []


def test_checks_that_read_no_vendor_say_so_once(env, monkeypatch):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["installed"]["fw_info"] = {"node-a": "1.0"}  # Prometheus answers all along
    sent = []
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: sent.append((a, k)) or "sent")
    state["latest"]["Board X BMC"] = ValueError("detail that must not be sent")
    sweep.run(db, s, notify_on=False)  # a quiet check stays quiet, and leaves the alert due
    assert not sent
    sweep.run(db, s)
    sweep.run(db, s)
    assert len(sent) == 1
    args, kwargs = sent[0]
    assert args[1] == "Problem: the check failed" and "no latest version could be read" in args[2]
    assert "detail" not in args[2] and kwargs["collapse"] == "check-failed"
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s, notify_on=False)  # a good quiet check ends the run of failures too
    gateway = product(name="Gateway OS", reader="supermicro", component="bmc")
    store.add(db, gateway | {"url": "https://vendor.example/gw"})  # never read
    sweep.run(db, s)  # one of two vendors read: partial, not failed
    assert len(sent) == 1
    state["latest"].clear()
    sweep.run(db, s)
    assert [a[1] for a, _ in sent] == ["Problem: the check failed"] * 2


def test_a_mail_that_failed_says_so_once_until_one_goes_out(env, monkeypatch):  # noqa: F811
    _, db, state = env
    for name in ("SMTP_HOST", "MAIL_FROM", "MAIL_TO"):
        monkeypatch.setenv(f"FIRMWATCH_{name}", "a@example.test")
    s = config.load()
    bmc(db)
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s)  # the baseline: no mail is due
    seen = []
    refused = "failed: ConnectionRefusedError"
    for version, result in (("1.1", refused), ("1.2", refused), ("1.3", "sent"), ("1.4", refused)):
        monkeypatch.setattr(sweep.mail, "send", lambda *_a, _result=result, **_k: _result)
        state["latest"]["Board X BMC"] = version
        sweep.run(db, s)
        seen.append(state["pushed"].count("Problem: the mail failed"))
    assert seen == [1, 1, 1, 2]
    # the release alert itself still went each time
    assert state["pushed"].count("New firmware: Board X BMC") == 4


def test_a_release_skipped_before_its_alert_went_is_not_announced(env):  # noqa: F811
    s, db, state = env
    pid = bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0", "node-b": "1.0"}
    sweep.run(db, s)
    state["latest"]["Board X BMC"], state["push"] = "1.1", "failed: ConnectionError"
    sweep.run(db, s)
    with db.tx() as c:
        store.skip(c, pid, "node-a", "1.1", "Waiting for a window.", runs.now())
    sweep.run(db, s)
    assert db.one("SELECT alerted FROM products")["alerted"] == "1.0"  # node-b is behind: still due
    with db.tx() as c:
        store.skip(c, pid, "node-b", "1.1", "Waiting for a window.", runs.now())
    state["push"] = "sent"
    sweep.run(db, s)
    assert state["pushed"] == []
    assert db.one("SELECT alerted FROM products")["alerted"] == "1.1"

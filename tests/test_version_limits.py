"""A version that cannot be one is a failed read of its own product, and one already stored is
unknown. Every device and product here is invented."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import pytest
from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import installed, status, sweep
from firmwatch.web import create_app
from test_app import BASE, bmc, env, product  # noqa: F401  # pylint: disable=unused-import

READ = installed.read  # the real one: ``env`` replaces it
HUGE = "1." + "9" * 5000
LONG = "1." + "0" * 58 + "1"  # 61 characters
REFUSED = [
    (HUGE, "longer than 60 characters"),
    (LONG, "longer than 60 characters"),
    ("1.1 (build 5)", "a character that no version has"),
]


def two_products(env):  # noqa: F811
    """A board read through a query and a gateway with a typed version, both checked once."""
    s, db, state = env
    pid = bmc(db)
    store.add(
        db,
        product(name="Gateway OS", reader="mikrotik", url="https://gw.example/f", installed="2.0"),
    )
    state["latest"] |= {"Board X BMC": "1.0", "Gateway OS": "2.0"}
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    sweep.run(db, s)
    assert [p.state for p in status.products(db)] == ["current", "current"]
    return pid


@pytest.mark.parametrize("version, why", REFUSED)
def test_a_refused_latest_version_fails_its_own_product_only(env, version, why):  # noqa: F811
    s, db, state = env
    two_products(env)
    state["latest"] |= {"Board X BMC": version, "Gateway OS": "2.1"}
    sweep.run(db, s)
    board, gateway = status.products(db)
    assert board.row["latest"] == "1.0" and board.state == "failed"
    assert why in board.row["error"]
    assert gateway.state == "behind" and state["pushed"] == ["New firmware: Gateway OS"]
    page = TestClient(create_app(s, db), base_url=BASE).get("/issues")
    assert page.status_code == 200 and why in page.text


@pytest.mark.parametrize("version, why", REFUSED)
def test_a_refused_installed_version_keeps_the_last_reading(
    env, monkeypatch, version, why  # noqa: F811
):
    s, db, _ = env
    two_products(env)

    class Answer:
        """What Prometheus answers for one device."""

        def json(self):
            series = {"metric": {"node": "node-a", "bmc_version": version}}
            return {"status": "success", "data": {"result": [series]}}

    monkeypatch.setattr(installed.net, "request", lambda *_a, **_k: Answer())
    monkeypatch.setattr(installed, "read", READ)
    sweep.refresh_installed(db, s)
    board, gateway = status.products(db)
    assert [(d.installed, d.state) for d in board.devices] == [("1.0", "failed")]
    assert why in board.row["devices_error"] and gateway.state == "current"
    page = TestClient(create_app(s, db), base_url=BASE).get("/issues")
    assert page.status_code == 200 and why in page.text


@pytest.mark.parametrize("version", [HUGE, LONG])
@pytest.mark.parametrize("field", ["latest", "installed"])
def test_a_stored_version_past_the_limit_is_unknown(env, field, version):  # noqa: F811
    """The limits hold for what the database already has, on the pages and in the alerts."""
    s, db, state = env
    pid = two_products(env)
    if field == "latest":
        db.run("UPDATE products SET latest = ? WHERE id = ?", version, pid)
    else:
        db.run("UPDATE devices SET installed = ? WHERE product_id = ?", version, pid)
        db.run("UPDATE products SET latest = '1.1' WHERE id = ?", pid)
    db.run("UPDATE products SET latest = '2.1' WHERE name = 'Gateway OS'")
    assert [p.state for p in status.products(db)] == ["unknown", "behind"]
    client = TestClient(create_app(s, db), base_url=BASE)
    for path in ("/", "/devices", "/products", "/api/v1/products", "/metrics"):
        assert client.get(path).status_code == 200, path
    due, waiting = sweep._due(db, set())  # pylint: disable=protected-access
    assert waiting == 0
    assert sweep.deliver(db, s, due) == "sent"
    assert "New firmware: Gateway OS" in state["pushed"]

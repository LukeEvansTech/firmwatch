"""The phone's JSON. ``tests/fixtures/phone/*.json`` are the server's exact answers to invented
products and devices; the phone app decodes copies of the same files. To write them again after
a deliberate change: ``FIXTURES=write python -m pytest tests/test_phone.py``."""

import json
import os
import re
from pathlib import Path

from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import sweep
from firmwatch.web import create_app
from test_app import env, product  # noqa: F401  # pylint: disable=unused-import

FIXTURES = Path(__file__).parent / "fixtures" / "phone"
# "product" is the route a tapped alert opens: one product by its number
NAMES = ("updates", "products", "product", "status", "runs", "notifications")
WHEN = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
TOOK = re.compile(r'"seconds": [\d.]+')
PATTERN = {"reader": "pattern", "pattern": r"(\d+\.\d+\.\d+)"}
QUERY = {"device_label": "node", "version_label": "version"}
SAVED = "2026-01-02 08:00:00"


def invented(db, s, state):
    """One product in each standing the phone draws."""
    for name, more in (
        ("Board X BMC", {"query": "bmc_info"} | QUERY),
        ("Rack PDU network card", {"query": "pdu_info"} | QUERY),
        ("Drive D7 SSD", {"query": "disk_info"} | QUERY),
        ("Switch S24", {"installed": "7.2.0"}),
        ("Router R5", {}),
        ("Camera hub", {"installed": "2.0.1"}),
    ):
        slug = name.lower().replace(" ", "-")
        store.add(db, product(name=name, url=f"https://vendor.example/{slug}", **PATTERN, **more))
    store.add(db, product(name="Label printer", reader="none"))
    state["latest"] = {
        "Board X BMC": "1.4.2",
        "Rack PDU network card": "3.1.0",
        "Drive D7 SSD": "9.0.3",
        "Switch S24": "7.2.0",
        "Router R5": "5.6.1",
    }  # Camera hub has none: its check fails
    state["installed"] = {
        "bmc_info": {"node-a": "1.4.2", "node-b": "1.3.9", "node-c": "1.3.9"},
        "pdu_info": {"pdu-1": "3.0.4"},
        "disk_info": {"node-a sda": "9.0.3", "node-a sdb": "9.0.1", "node-b sda": "9.0.3"},
    }
    sweep.run(db, s)
    # Updates sorts by when a release was first seen: one moment for all, so a check that
    # crosses a second cannot reorder them
    db.run("UPDATE products SET latest_since = ? WHERE latest_since != ''", SAVED)

    def pid(name):
        return db.one("SELECT id FROM products WHERE name = ?", name)["id"]

    db.run(
        "INSERT INTO skips (product_id, device, version, reason, saved) VALUES (?, ?, ?, ?, ?)",
        pid("Board X BMC"),
        "node-c",
        "1.4.2",
        "Waiting for the vendor to fix fan control.",
        SAVED,
    )
    db.run(
        "INSERT INTO corrections (product_id, device, reads, installed, reason, saved)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        pid("Drive D7 SSD"),
        "node-a sdb",
        "9.0.1",
        "9.0.3",
        "Flashed live; the source reads the old version until a restart.",
        SAVED,
    )
    sweep.notify.keep(
        db, "New firmware: Router R5", "5.6.1", "sent", open=f"products/{pid('Router R5')}"
    )


def test_the_phone_fixtures_are_the_routes_answers(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    for name in NAMES:
        got = client.get("/api/v1/products/5" if name == "product" else f"/api/v1/{name}")
        assert got.status_code == 200, name
        # the times and durations are the run's own: compared as one fixed moment and length
        text = WHEN.sub("2026-01-02T08:00:00Z", json.dumps(got.json(), indent=2)) + "\n"
        text = TOOK.sub('"seconds": 0.0', text)
        path = FIXTURES / f"{name}.json"
        if os.environ.get("FIXTURES") == "write":
            path.write_text(text, encoding="utf-8")
        assert text == path.read_text(encoding="utf-8"), name
    assert client.get("/api/v1/products/99").status_code == 404


def test_a_skip_from_the_phone_needs_a_reason_and_what_it_saw(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    path, sent = "/api/v1/products/1/skip", {"device": "node-b", "version": "1.4.2"}
    sent["first_seen_at"] = client.get("/api/v1/products/1").json()["first_seen_at"]
    skips = "SELECT device, version, reason FROM skips ORDER BY device"
    before = [tuple(r) for r in db.all(skips)]

    blank = client.post(path, json=sent | {"reason": " "})
    assert (blank.status_code, blank.json()["field"]) == (400, "reason")
    why = {"reason": "Waiting for a maintenance window."}
    for stale in (
        {"version": "1.4.1"},
        {"first_seen_at": "2020-01-01T00:00:00Z"},
        {"device": "node-a"},
        {"device": "node-c"},
    ):
        assert client.post(path, json=sent | why | stale).status_code == 409, stale
    assert client.post(path, json=sent | why | {"version": "1"}).json()["current"] == "1.4.2"
    assert client.post("/api/v1/products/99/skip", json=sent | why).status_code == 404
    other = {"origin": "https://other.example"}
    assert client.post(path, json=sent | why, headers=other).status_code == 403
    assert [tuple(r) for r in db.all(skips)] == before

    got = client.post(path, json=sent | why)
    assert got.status_code == 200
    assert got.json() == client.get("/api/v1/products/1").json()
    assert {d["name"]: d["state"] for d in got.json()["devices"]}["node-b"] == "skipped"
    assert client.post(path, json=sent | why).status_code == 409  # a second press changes nothing

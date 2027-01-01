"""The phone's JSON. ``tests/fixtures/phone/*.json`` are the server's exact answers to invented
products and devices; the phone app decodes copies of the same files. To write them again after
a deliberate change: ``FIXTURES=write python -m pytest tests/test_phone.py``."""

import json
import os
import re
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from fieldkit import runs, scheduler
from firmwatch import db as store
from firmwatch import files, logos, status, sweep, versions
from firmwatch.web import create_app, phone
from test_app import bmc, env, product  # noqa: F401  # pylint: disable=unused-import
from test_logos import png

FIXTURES = Path(__file__).parent / "fixtures" / "phone"
# "product" is the route a tapped alert opens: one product by its number
NAMES = ("updates", "products", "product", "files", "form", "status", "runs", "notifications")
ROUTES = {"product": "products/5", "files": "products/5/files", "form": "products/5/form"}
WHEN = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
TOOK = re.compile(r'"seconds": [\d.]+')
# what tells one skip or product from another is random
RANDOM = re.compile(r'(?<=")[0-9A-F]{32}(?=[":])')
PATTERN = {"reader": "pattern", "pattern": r"(\d+\.\d+\.\d+)"}
QUERY = {"device_label": "node", "version_label": "version"}
SAVED = "2026-01-02 08:00:00"


def invented(db, s, state):
    """One product in each standing the phone draws."""
    for name, more in (
        ("Board X BMC", {"query": "bmc_info", "maker": "Acme", "kind": "server"} | QUERY),
        ("Rack PDU network card", {"query": "pdu_info", "kind": "power"} | QUERY),
        ("Drive D7 SSD", {"query": "disk_info", "kind": "drive"} | QUERY),
        ("Switch S24", {"installed": "7.2.0", "maker": "Acme", "kind": "network"}),
        ("Router R5", {"kind": "network"}),
        ("Camera hub", {"installed": "2.0.1", "kind": "home"}),
    ):
        slug = name.lower().replace(" ", "-")
        store.add(db, product(name=name, url=f"https://vendor.example/{slug}", **PATTERN, **more))
    store.add(db, product(name="Label printer", reader="none", kind="printer"))
    logos.save(db, "Acme", png(tail=b"maker"), "")
    logos.save(db, "node-b", png(tail=b"host"), "")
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
        "INSERT INTO skips (product_id, device, version, reason, saved, instance)"
        " VALUES (?, ?, ?, ?, ?, hex(randomblob(16)))",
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
    router = db.one("SELECT * FROM products WHERE name = 'Router R5'")
    data = s.common.db_path.parent
    for version, name, origin in (
        ("5.5.0", "router-r5-5.5.0.zip", "https://vendor.example/router-r5-5.5.0.zip"),
        ("5.6.0", "router-r5-5.6.0.zip", "https://vendor.example/router-r5-5.6.0.zip"),
        ("5.6.1", "router-r5-5.6.1.zip", "upload"),
    ):
        files.save(db, data, router, version, name, origin, [b"0" * 1572864])
    db.run("UPDATE files SET saved = '2026-01-0' || id || ' 08:00:00'")
    fixed = [
        {"change": "Fixes a restart when two links drop.", "quote": "fixed a reboot on link loss"},
        {"change": "Adds a setting for the fan speed.", "quote": "new fan speed option"},
    ]
    for version, changes in (("5.6.1", fixed), ("5.6.0", [])):
        db.run(
            "INSERT INTO notes (product_id, version, changes, texts, made) VALUES (?, ?, ?, ?, ?)",
            router["id"],
            version,
            json.dumps(changes),
            json.dumps([{"label": "Vendor page", "text": "invented"}]),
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
        got = client.get(f"/api/v1/{ROUTES.get(name, name)}")
        assert got.status_code == 200, name
        # the times and durations are the run's own: compared as one fixed moment and length
        text = WHEN.sub("2026-01-02T08:00:00Z", json.dumps(got.json(), indent=2)) + "\n"
        text = RANDOM.sub("0A" * 16, text)
        text = TOOK.sub('"seconds": 0.0', text)
        path = FIXTURES / f"{name}.json"
        if os.environ.get("FIXTURES") == "write":
            path.write_text(text, encoding="utf-8")
        assert text == path.read_text(encoding="utf-8"), name
    assert client.get("/api/v1/products/99").status_code == 404


def test_the_phone_downloads_a_kept_file_and_reads_why_one_is_missing(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    kept = client.get("/api/v1/products/5/files").json()
    assert [v["version"] for v in kept["versions"]] == ["5.6.1", "5.6.0", "5.5.0"]
    assert [bool(v["changes"]) for v in kept["versions"]] == [True, False, False]
    got = client.get(kept["versions"][0]["files"][0]["url"])
    assert got.status_code == 200 and len(got.content) == 1572864
    db.run("UPDATE products SET file_error = 'HTTP 403' WHERE id = 1")
    assert client.get("/api/v1/products/1/files").json() == {"error": "HTTP 403", "versions": []}
    assert client.get("/api/v1/products/99/files").status_code == 404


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


def test_the_phone_undoes_a_skip_it_showed_and_no_other(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    before = client.get("/api/v1/products/1").json()
    sent = {"device": "node-b", "version": "1.4.2", "first_seen_at": before["first_seen_at"]}
    skipped = client.post("/api/v1/products/1/skip", json=sent | {"reason": "Waiting."}).json()
    device = next(d for d in skipped["devices"] if d["name"] == "node-b")
    path, sent = "/api/v1/products/1/unskip", sent | {"skip_id": device["skip_id"]}
    for stale in ({"version": "1"}, {"device": "node-c"}, {"skip_id": "x"}, {"skip_id": ""}):
        assert client.post(path, json=sent | stale).status_code == 409, stale
    other = {"origin": "https://other.example"}
    assert client.post(path, json=sent, headers=other).status_code == 403
    assert client.post(path, json=sent).json() == before
    assert client.post(path, json=sent).status_code == 409


def test_the_phone_sets_a_version_by_hand_and_takes_it_back(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    before = client.get("/api/v1/products/1").json()
    path = "/api/v1/products/1/installed"
    sent = {"device": "node-b", "reads": "1.3.9", "installed": "1.3.9", "version": "1.4.2"}
    sent |= {"seen": before["seen"], "reason": "Flashed today."}
    blank = client.post(path, json=sent | {"reason": " "})
    assert (blank.status_code, blank.json()["field"]) == (400, "reason")
    for stale in (
        {"version": "1"},
        {"reads": "1"},
        {"installed": "1"},
        {"seen": "x:1"},
        {"seen": ""},
    ):
        assert client.post(path, json=sent | stale).status_code == 409, stale
    other = {"origin": "https://other.example"}
    assert client.post(path, json=sent, headers=other).status_code == 403
    device = client.post(path, json=sent).json()["devices"][1]
    assert (device["installed"], device["reads"], device["by_hand"], device["state"]) == (
        "1.4.2",
        "1.3.9",
        "Flashed today.",
        "current",
    )
    undo = {"device": "node-b", "reads": "1.3.9", "installed": "1.4.2", "by_hand": "Flashed today."}
    undo["seen"] = before["seen"]
    assert device["saved"]
    assert client.post(f"{path}/undo", json=undo | {"saved": "older"}).status_code == 409
    for stale in ({"installed": "1"}, {"by_hand": "x"}, {"seen": "x:1"}, {"device": "node-a"}):
        assert client.post(f"{path}/undo", json=undo | stale).status_code == 409, stale
    assert client.post(f"{path}/undo", json=undo).json() == before
    assert client.post(f"{path}/undo", json=undo).status_code == 409


def test_the_phone_starts_a_check_unless_one_is_running(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    other = {"origin": "https://other.example"}
    assert client.post("/api/v1/check", headers=other).status_code == 403
    with runs.only(db) as mine:
        assert mine
        busy = client.post("/api/v1/check")
        assert (busy.status_code, busy.json()["error"]) == (422, "A check is already running.")
    count = "SELECT COUNT(*) AS n FROM runs"
    had = db.one(count)["n"]
    assert client.post("/api/v1/check").status_code == 202
    ended = "SELECT COUNT(*) AS n FROM runs WHERE finished IS NOT NULL"
    deadline = time.monotonic() + 30
    while db.one(ended)["n"] == had and time.monotonic() < deadline:
        time.sleep(0.05)
    assert db.one(ended)["n"] == had + 1
    app = FastAPI()
    phone(app, db, s, lambda trigger: "failed")
    broken = TestClient(app, base_url="https://firmwatch.example.test").post("/api/v1/check")
    assert (broken.status_code, broken.json()["error"]) == (503, "The check could not be started.")


def test_the_phone_edits_a_product_with_the_page_s_own_form(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    # one list of fields for the page and the phone, with every scheme named
    assert {f[0] for f in store.FORM} == set(store.FIELDS)
    assert set(store.SCHEME_LABELS) == set(versions.SCHEMES)
    form = client.get("/api/v1/products/4/form").json()

    def filled(**typed):
        """What the phone sends: every field that holds something."""
        values = {f["name"]: f["value"] for f in form["groups"][0]["fields"]} | typed
        return {"seen": form["seen"]} | {k: v for k, v in values.items() if v}

    path, stored = "/api/v1/products/4", dict(db.one("SELECT * FROM products WHERE id = 4"))
    assert client.put(path, json=filled()).status_code == 200  # nothing changed, nothing written
    assert dict(db.one("SELECT * FROM products WHERE id = 4")) == stored
    refused = client.put(path, json=filled(url="ftp://vendor.example"))
    assert (refused.status_code, refused.json()["error"]) == (
        422,
        "The page must be an http or https address.",
    )
    # an address the phone cannot read as a URL would hide every product there
    for url in ("https://ven dor.example", "https://ven<dor.example", " https://vendor.example"):
        assert client.put(path, json=filled(url=url)).status_code == 422, url
    other = {"origin": "https://other.example"}
    assert client.put(path, json=filled(installed="7.1.0"), headers=other).status_code == 403
    for seen in ("", "x", "x:y", "x:" + "9" * 30):
        assert client.put(path, json=filled() | {"seen": seen}).status_code == 400, seen
    got = client.put(path, json=filled(installed="7.1.0")).json()
    assert (got["devices"][0]["installed"], got["state"]) == ("7.1.0", "behind")
    again = client.put(path, json=filled(installed="7.0.0"))
    assert again.status_code == 409 and again.json()["form"]["seen"] == got["seen"]
    # a removed product's number given to a new one: its form is not this one's
    moved = client.put(path, json=filled() | {"seen": "x:1"})
    assert moved.status_code == 409 and "form" not in moved.json()
    form = client.get("/api/v1/products/4/form").json()
    assert client.put(path, json=filled(installed="")).json()["devices"] == []
    assert client.get("/api/v1/products/99/form").status_code == 404
    assert client.put("/api/v1/products/99", json=filled()).status_code == 404


def test_out_of_range_numbers_cannot_change_a_product_or_attach_a_file(env):  # noqa: F811
    s, db, _ = env
    pid = bmc(db)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    before = dict(db.one("SELECT * FROM products WHERE id = ?", pid))
    form = {"instance": before["instance"], "rev": before["rev"]}
    seen = client.get(f"/api/v1/products/{pid}/form").json()["seen"]
    proof = store.confirmation(db, pid)["proof"]
    for number in (2**63, -(2**63) - 1, 0, 99):
        path = f"/products/{number}"
        assert client.put("/api/v1" + path, json={"seen": seen}).status_code == 404
        assert client.post(path, data=form).status_code == 409
        upload = client.post(
            path + "/files",
            data=form | {"version": "1.2"},
            files={"file": ("bmc.zip", b"firmware")},
        )
        assert upload.status_code == 409
        stale = {"rev": number, "instance": form["instance"], "proof": proof}
        assert client.post(f"/products/{pid}", data=stale).status_code == 409
        assert client.post(f"/products/{pid}/remove", data=stale).status_code == 409
    assert dict(db.one("SELECT * FROM products WHERE id = ?", pid)) == before
    assert db.all("SELECT * FROM files") == []


def test_uploading_the_file_that_could_not_be_fetched_clears_the_failure(env):  # noqa: F811
    s, db, _ = env
    pid = bmc(db)
    db.run("UPDATE products SET latest = '1.1', file_error = 'HTTP 403'")
    row = db.one("SELECT * FROM products WHERE id = ?", pid)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    for version, left in (("1.0", "HTTP 403"), ("1.1", None)):
        sent = {"version": version, "instance": row["instance"], "rev": row["rev"]}
        got = client.post(
            f"/products/{pid}/files",
            data=sent,
            files={"file": ("bmc.zip", b"firmware")},
            follow_redirects=False,
        )
        assert got.status_code == 303
        assert client.get(f"/api/v1/products/{pid}/files").json()["error"] == left


def test_updates_distinguish_a_quiet_fleet_from_missing_or_skipped_checks(env):  # noqa: F811
    s, db, state = env
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")

    def coverage():
        check = client.get("/api/v1/updates").json()["coverage"]
        assert check["title"] in client.get("/").text
        return check

    assert coverage()["path"] == "/products?open=add#add"
    pid = bmc(db)
    assert coverage()["last_success_at"] is None
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"host-a": "1.1"}
    sweep.run(db, s)
    checked = coverage()
    assert checked["tone"] == "ok" and checked["last_success_at"]
    assert checked["text"].startswith("1 current")
    state["installed"]["fw_info"] = {"host-a": "1.0"}
    sweep.run(db, s)
    with db.tx() as c:
        store.skip(c, pid, "host-a", "1.1", "later", SAVED)
    skipped = coverage()
    assert skipped["title"] == "No updates need action" and skipped["tone"] != "ok"
    assert "1 skipped" in skipped["text"] and skipped["path"] == "/devices"
    state["latest"].clear()
    sweep.run(db, s)
    failed = coverage()
    assert failed["tone"] == "bad" and failed["path"] == "/runs"
    assert failed["last_success_at"] and "1 unverified" in failed["text"]
    state["latest"]["Board X BMC"] = "1.1"
    sweep.run(db, s)
    db.run("UPDATE runs SET finished = '2020-01-02 06:00:00'")
    assert "overdue" in coverage()["title"]


def test_updates_count_hand_set_devices_within_their_standing(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    updates = client.get("/api/v1/updates").json()
    assert updates["devices_behind"] == 2
    assert updates["coverage"]["tone"] == "warn"
    assert updates["coverage"]["text"] == (
        "5 current, 2 behind, 1 skipped, 1 unverified. Of these, 1 set by hand. "
        "1 product has no installed version. 1 product needs a manual vendor check."
    )


def test_one_product_reads_only_its_own_status_at_any_fleet_size(env, monkeypatch):  # noqa: F811
    s, db, state = env
    pid = bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"host-a": "1.0"}
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    expected = client.get("/api/v1/products").json()["items"][0]
    queries = []

    def trace(read):
        def counted(sql, *args):
            if any(
                f"FROM {table}" in sql for table in ("products", "devices", "skips", "corrections")
            ):
                queries.append(sql)
            return read(sql, *args)

        return counted

    monkeypatch.setattr(db, "one", trace(db.one))
    monkeypatch.setattr(db, "all", trace(db.all))
    previous = 1
    for size in (1, 100, 500):
        with db.tx() as c:
            c.executemany(
                "INSERT INTO products(name, reader, query) VALUES (?, 'pattern', 'info')",
                [(f"Fixture {i}",) for i in range(previous, size)],
            )
        previous = size
        queries.clear()
        assert client.get(f"/api/v1/products/{pid}").json() == expected
        assert len(queries) == 4

    queries.clear()
    sent = {
        "device": "host-a",
        "version": "1.1",
        "first_seen_at": expected["first_seen_at"],
        "reason": "later",
    }
    assert client.post(f"/api/v1/products/{pid}/skip", json=sent).json()["state"] == "skipped"
    assert len(queries) == 8  # validation and response


def test_an_old_web_form_cannot_undo_a_new_correction(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    row = db.one("SELECT * FROM corrections")
    path = f"/products/{row['product_id']}/installed/undo"

    def shown():
        body = client.get("/").text.split(f'action="{path}"')[1].split("</form>")[0]
        return dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', body))

    stale = shown()
    db.run("UPDATE corrections SET reason = 'new reason'")
    for old in (stale, shown() | {"seen": "other:1"}):
        response = client.post(path, data=old)
        assert response.status_code == 409 and "Reload Updates" in response.text
        assert db.one("SELECT reason FROM corrections")["reason"] == "new reason"
    db.run("UPDATE corrections SET reason = ?", "line one\nline two\r\n100%")
    earlier = shown()
    db.run("UPDATE corrections SET saved = '2026-01-03 01:00:00'")
    assert client.post(path, data=earlier).status_code == 409
    current = shown()
    db.run("UPDATE devices SET installed = '8' WHERE device = ?", row["device"])
    assert client.post(path, data=current).status_code == 409
    db.run("UPDATE devices SET installed = ? WHERE device = ?", row["reads"], row["device"])
    assert client.post(path, data=current, follow_redirects=False).status_code == 303
    assert not db.all("SELECT * FROM corrections")


def test_an_oversized_product_number_is_unknown_even_for_a_skip(env):  # noqa: F811
    s, db, _ = env
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    path = f"/api/v1/products/{2**63}"
    assert client.get(path).status_code == 404
    sent = {"device": "host", "version": "1.1", "first_seen_at": SAVED, "reason": "later"}
    assert client.post(path + "/skip", json=sent).status_code == 404
    undo = {"device": "host", "reads": "1", "installed": "2", "by_hand": "ok", "seen": "x:1"}
    assert client.post(path + "/installed/undo", json=undo).status_code == 409
    assert client.post(path + "/installed", json=undo | sent).status_code == 409


def test_the_form_and_files_of_a_number_no_product_can_have_are_not_found(env):  # noqa: F811
    s, db, _ = env
    bmc(db)
    last = 2**63 - 1  # the largest number SQLite can hold
    db.run("UPDATE products SET id = ?", last)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    for part in ("", "/form", "/files"):
        assert client.get(f"/api/v1/products/{last}{part}").status_code == 200
        unknown = client.get(f"/api/v1/products/99{part}")
        assert unknown.status_code == 404
        for number in (last + 1, 0, -(2**63) - 1):
            response = client.get(f"/api/v1/products/{number}{part}")
            assert (response.status_code, response.json()) == (404, unknown.json())


def test_running_does_not_erase_failed_or_incomplete_coverage(env):  # noqa: F811
    s, db, state = env
    bmc(db)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"host-a": "1.0"}
    sweep.run(db, s)
    state["installed"].clear()
    sweep.refresh_installed(db, s)
    updates = client.get("/api/v1/updates").json()
    assert updates["devices_behind"] == 1 and updates["coverage"]["tone"] == "warn"
    state["latest"].clear()
    sweep.run(db, s)
    with runs.only(db):
        runs.start(db)
        check = client.get("/api/v1/updates").json()["coverage"]
        assert check["tone"] == "bad" and "in progress" in check["text"]


def test_phone_undo_checks_the_displayed_correction_stamp(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    path = "/api/v1/products/3"
    shown = client.get(path).json()
    device = next(d for d in shown["devices"] if d["by_hand"])
    undo = {k: device[k] for k in ("reads", "installed", "by_hand", "saved")}
    undo.update(device=device["name"], seen=shown["seen"])
    db.run("UPDATE corrections SET saved = 'replacement'")
    assert client.post(path + "/installed/undo", json=undo).status_code == 409
    undo["saved"] = "replacement"
    assert client.post(path + "/installed/undo", json=undo).status_code == 200


def test_manual_vendor_checks_never_count_as_a_failed_read(env):  # noqa: F811
    s, db, state = env
    store.add(db, product(name="Printer", reader="none", installed="2"))
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    sweep.run(db, s)
    check = client.get("/api/v1/updates").json()["coverage"]
    assert check["tone"] == "plain" and "by hand" in check["title"]
    bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"host-a": "1.1"}
    sweep.run(db, s)
    check = client.get("/api/v1/updates").json()["coverage"]
    assert check["tone"] == "plain" and "1 product needs a manual vendor check" in check["text"]
    assert "1 current" in check["text"] and "0 unverified" in check["text"]


def test_a_new_check_never_certifies_old_devices(env, monkeypatch):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"host-a": "1.1"}
    sweep.run(db, s)
    runs.finish(db, runs.start(db), status="failed", error="unreadable")
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    read = status.products

    def interrupted(database):
        old = read(database)
        monkeypatch.setattr(status, "products", read)
        state["latest"]["Board X BMC"] = "1.2"
        sweep.run(db, s)
        return old

    monkeypatch.setattr(status, "products", interrupted)
    old = client.get("/api/v1/updates").json()
    assert not old["behind"] and old["coverage"]["tone"] == "bad"
    assert client.get("/api/v1/updates").json()["devices_behind"] == 1


def test_a_check_covers_only_its_own_slot(env, monkeypatch):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"host-a": "1.1"}
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    sweep.run(db, s)
    db.run("UPDATE runs SET finished = '2026-01-01 06:00:04'")
    missed = scheduler.missed
    at = runs.parse("2026-01-02 06:00:06")
    monkeypatch.setattr(scheduler, "missed", lambda expr, tz, last: missed(expr, tz, last, at))

    def check():
        return client.get("/api/v1/updates").json()["coverage"]

    assert "overdue" in check()["title"]
    with runs.only(db):
        runs.start(db)
        assert check()["title"] == "Checking firmware"
        db.run("UPDATE products SET devices_error = 'no answer'")
        assert "missing" in check()["title"]
        db.run("UPDATE runs SET finished = '2025-12-31 06:00:04' WHERE id = 1")
        assert "overdue" in check()["title"] and "installed versions" in check()["text"]
        db.run("UPDATE runs SET alerts = 'failed to send' WHERE id = 1")
        assert check()["tone"] == "bad" and "alert" in check()["title"]
        assert "installed versions" in check()["text"]


def test_manual_products_still_warn_about_old_installed_versions(env):  # noqa: F811
    s, db, state = env
    store.add(db, product(name="Printer", reader="none", query="printer_info", **QUERY))
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")

    def coverage():
        return client.get("/api/v1/updates").json()["coverage"]

    state["installed"]["printer_info"] = {"desk": "1.2"}
    sweep.run(db, s)
    assert coverage()["tone"] == "plain"
    state["installed"].clear()
    sweep.refresh_installed(db, s)
    check = coverage()
    assert check["tone"] == "warn" and "installed versions" in check["text"]
    assert check["path"] == "/devices" and check["text"] in client.get("/").text
    sweep.run(db, s)
    failed = coverage()
    assert failed["tone"] == "bad" and failed["path"] == "/runs"
    assert "installed versions" in failed["text"]
    state["installed"]["printer_info"] = {"desk": "1.3"}
    sweep.run(db, s)
    assert coverage()["tone"] == "plain"
    runs.finish(db, runs.start(db), status="failed", error="unreadable")
    assert coverage()["tone"] == "bad" and "did not finish" in coverage()["title"]


def test_failed_delivery_never_hides_a_failed_check(env):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"host-a": "1.0"}
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    sweep.run(db, s)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"].clear()
    state["push"] = "failed: ConnectionError"
    partial = sweep.run(db, s)
    check = client.get("/api/v1/updates").json()["coverage"]
    assert "partial" in check["title"] and "alert" in check["title"]
    db.run("UPDATE runs SET status = 'failed' WHERE id = ?", partial)
    failed = client.get("/api/v1/updates").json()["coverage"]
    assert failed["tone"] == "bad" and "did not finish successfully" in failed["title"]
    assert "alert" in failed["title"] and failed["path"] == "/runs"

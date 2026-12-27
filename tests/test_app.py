"""The behaviours Firmwatch keeps, with vendor pages, Prometheus and the sends stubbed.
Every device and product here is invented."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import html
import io
import re
import ssl
import subprocess
import urllib.error
import zipfile

import pytest
from fastapi.testclient import TestClient
from fieldkit import pages, runs
from firmwatch import config
from firmwatch import db as store
from firmwatch import files, notes, status, sweep, web
from firmwatch.web import create_app

BASE = "https://firmwatch.example.test"


def product(**given):
    p = {f: "" for f in store.FIELDS} | {"scheme": "dotted"}
    return p | given


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    monkeypatch.setenv("FIRMWATCH_PROMETHEUS_URL", "http://prometheus.example.test:9090")
    monkeypatch.setenv("APPRISE_URLS", "json://alerts.example.test")
    s = config.load()
    db = store.open_db(s.common.db_path)
    state = {"latest": {}, "installed": {}, "push": "sent", "pushed": []}

    def read(p):
        v = state["latest"].get(p["name"])
        if isinstance(v, Exception):
            raise v
        if v is None:
            raise ValueError("no version on the page")
        return v

    def installed(_url, query, _dev, _ver):
        v = state["installed"].get(query)
        if v is None:
            raise ValueError("the query found no device with both labels")
        return v

    def push(_urls, title, *_a, **k):
        state["sent_with"] = k
        if state["push"] == "sent":
            state["pushed"].append(title)
        return state["push"]

    monkeypatch.setattr(sweep.sources, "read", read)
    monkeypatch.setattr(sweep.installed, "read", installed)
    monkeypatch.setattr(sweep.notify, "send", push)
    return s, db, state


def bmc(db):
    return store.add(
        db,
        product(
            name="Board X BMC",
            reader="supermicro",
            component="bmc",
            url="https://vendor.example/bmc",
            query="fw_info",
            device_label="node",
            version_label="bmc_version",
        ),
    )


def test_first_read_is_a_baseline_then_one_alert_per_new_version(env):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "01.08.05"
    state["installed"]["fw_info"] = {"node-a": "01.08.03", "node-b": "01.08.05"}
    sweep.run(db, s)
    assert state["pushed"] == []  # behind on day one, but a baseline is never announced
    [p] = status.products(db)
    assert [d.state for d in p.devices] == ["behind", "current"]
    state["latest"]["Board X BMC"] = "01.08.07"
    sweep.run(db, s)
    sweep.run(db, s)
    assert state["pushed"] == ["New firmware: Board X BMC"]


def test_a_failed_send_leaves_the_release_due(env):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    sweep.run(db, s)
    state["latest"]["Board X BMC"], state["installed"]["fw_info"] = "1.1", {"node-a": "1.0"}
    state["push"] = "failed: ConnectionError"
    run_id = sweep.run(db, s)
    assert db.one("SELECT alerts FROM runs WHERE id = ?", run_id)["alerts"].startswith("failed")
    state["push"] = "sent"
    sweep.run(db, s)
    assert state["pushed"] == ["New firmware: Board X BMC"]


def test_a_release_every_device_already_runs_is_not_announced(env):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    sweep.run(db, s)
    state["latest"]["Board X BMC"], state["installed"]["fw_info"] = "1.1", {"node-a": "1.1"}
    sweep.run(db, s)
    assert state["pushed"] == []


def test_a_failed_read_keeps_the_last_good_version_and_is_never_up_to_date(env):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    sweep.run(db, s)
    assert status.products(db)[0].state == "current"
    db.run("UPDATE runs SET finished = '2026-01-01 00:00:00'")  # so a later finish would show
    before = runs.last_success(db, sweep.DELIVERED)
    state["latest"]["Board X BMC"] = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
    run_id = sweep.run(db, s)
    [p] = status.products(db)
    assert p.row["latest"] == "1.0" and p.state == "failed"
    why = "HTTP 403, the vendor refused the read"
    assert why in TestClient(create_app(s, db), base_url=BASE).get("/runs").text
    # The only version source failed; installed versions alone do not make it a check.
    assert runs.last_success(db, sweep.DELIVERED) == before
    assert db.one("SELECT status FROM runs WHERE id = ?", run_id)["status"] == "failed"


def test_a_failure_reason_names_the_cause_never_the_address():
    tls = urllib.error.URLError(ssl.SSLCertVerificationError(1, "verify failed"))
    assert sweep.reason(tls) == "could not connect: the site's certificate is not trusted here"
    assert (
        sweep.reason(urllib.error.URLError(TimeoutError("x"))) == "could not connect (TimeoutError)"
    )
    assert "example" not in sweep.reason(urllib.error.URLError("https://vendor.example/x"))


def test_a_failed_installed_read_keeps_the_devices_last_read(env):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "0.9"}
    sweep.run(db, s)
    del state["installed"]["fw_info"]
    run_id = sweep.run(db, s)
    [p] = status.products(db)
    assert [(d.name, d.installed) for d in p.devices] == [("node-a", "0.9")]
    assert p.row["devices_error"]
    assert db.one("SELECT status FROM runs WHERE id = ?", run_id)["status"] == "partial"


def test_unreadable_versions_are_unknown_and_not_read_products_never_alert(env):
    s, db, state = env
    store.add(db, product(name="Printer", reader="none", url="https://vendor.example/p"))
    store.add(
        db,
        product(
            name="Drive",
            reader="pattern",
            pattern=r"E\d+",
            scheme="prefixed",
            url="https://vendor.example/d",
            installed="QX9",
        ),
    )
    state["latest"]["Drive"] = "E2010650"
    sweep.run(db, s)
    states = {p.row["name"]: p.state for p in status.products(db)}
    assert states == {"Drive": "unknown", "Printer": "not-read"}


def test_a_check_does_not_start_while_another_holds_the_lock(env):
    s, db, _ = env
    with runs.only(db):
        assert sweep.run(db, s) == 0
    assert sweep.run(db, s) > 0


def test_a_reading_never_lands_on_a_product_changed_during_the_check(env):
    s, db, state = env
    pid = bmc(db)
    snapshot = db.one("SELECT * FROM products WHERE id = ?", pid)
    store.change(db, pid, snapshot["rev"], {"url": "https://vendor.example/new"})
    state["latest"]["Board X BMC"] = "9.9"
    run_id = runs.start(db)
    sweep._latest(db, s, run_id, snapshot)  # pylint: disable=protected-access
    assert db.one("SELECT latest FROM products WHERE id = ?", pid)["latest"] is None


def test_the_form_writes_only_what_changed_and_refuses_a_stale_page(env):
    _, db, _ = env
    pid = bmc(db)
    rev = db.one("SELECT rev FROM products WHERE id = ?", pid)["rev"]
    db.run("UPDATE products SET latest = '1.0', alerted = '1.0' WHERE id = ?", pid)
    store.change(db, pid, rev, {"name": "Board X BMC", "installed": "", "query": "fw_info"})
    row = db.one("SELECT * FROM products WHERE id = ?", pid)
    assert row["rev"] == rev and row["latest"] == "1.0"  # nothing differed: nothing written
    store.change(db, pid, rev, {"name": "Board Y BMC"})
    row = db.one("SELECT * FROM products WHERE id = ?", pid)
    assert row["name"] == "Board Y BMC" and row["latest"] == "1.0"  # a rename keeps readings
    with pytest.raises(store.Stale):
        store.change(db, pid, rev, {"name": "Board Z BMC"})  # drawn before the rename
    assert db.one("SELECT name FROM products WHERE id = ?", pid)["name"] == "Board Y BMC"


@pytest.mark.parametrize(
    "bad",
    [
        {"url": "https://user:hunter@vendor.example/x"},
        {"url": "ftp://vendor.example/x"},
        {"reader": "pattern", "pattern": "("},
        {"component": ""},
        {"query": "up", "device_label": "", "version_label": "v"},
        {"scheme": "roman"},
        {"reader": "prometheus", "query": ""},
    ],
)
def test_invalid_products_are_refused_not_rewritten(env, bad):
    _, db, _ = env
    pid = bmc(db)
    before = dict(db.one("SELECT * FROM products WHERE id = ?", pid))
    with pytest.raises(store.Refused):
        store.change(db, pid, before["rev"], bad)
    assert dict(db.one("SELECT * FROM products WHERE id = ?", pid)) == before


def test_pages_forms_health_and_metrics(env, monkeypatch):
    s, db, state = env
    pid = bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    sweep.run(db, s)
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    client = TestClient(create_app(s, db), base_url=BASE)
    for path in ("/", "/devices", "/products", "/runs"):
        assert client.get(path).status_code == 200, path
    assert "node-a" in client.get("/").text
    assert "prometheus.example.test" not in client.get("/products").text
    # a product whose check failed is named on every status line, the shared Runs page's too
    db.run("UPDATE products SET error = 'no version on the page' WHERE id = ?", pid)
    for path in ("/", "/runs"):
        assert "Board X BMC: no version on the page" in client.get(path).text, path
    assert "Check now" in client.get("/runs").text and "Run now" not in client.get("/runs").text
    db.run("UPDATE products SET error = '' WHERE id = ?", pid)
    rev = db.one("SELECT rev FROM products WHERE id = ?", pid)["rev"]
    ok = client.post(
        f"/products/{pid}", data={"rev": rev, "installed": "x"}, follow_redirects=False
    )
    assert ok.status_code == 303
    # the form is on the page once per product and once to add: no ID is written twice
    ids = re.findall(r' id="([^"]+)"', client.get("/products").text)
    assert len(ids) == len(set(ids)) and f"p{pid}-url" in ids and "new-url" in ids
    # Products are folded; the one just applied opens again.
    folded = rf'<li id="p{pid}"[^>]*>\s*<details class="fold">'
    assert re.search(folded, client.get("/products").text)
    back = client.get(ok.headers["location"]).text
    assert re.search(folded.replace('"fold">', '"fold" open>'), back)
    assert client.post(f"/products/{pid}", data={"rev": rev, "installed": "y"}).status_code == 409
    assert client.post("/products", data={"name": "", "reader": "none"}).status_code == 400
    body = client.get("/metrics").text
    assert "firmwatch_products_behind 1" in body
    assert "firmwatch_last_success_timestamp_seconds 0" not in body
    # the metrics every app shares, read from the run ledger and the schedule
    assert "fieldkit_run_last_items" in body and "fieldkit_schedule_interval_seconds" in body
    assert client.get("/health").json()["ok"] is True


def test_only_our_hosts_are_answered_and_a_cross_site_write_is_refused(env, monkeypatch):
    s, db, _ = env
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    client = TestClient(create_app(s, db), base_url=BASE)
    assert TestClient(create_app(s, db)).get("/").status_code == 400  # Host: testserver
    assert client.post("/runs/now", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/runs/now", follow_redirects=False).status_code == 303


def test_devices_from_a_failed_installed_read_are_never_up_to_date(env):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    sweep.run(db, s)
    assert status.products(db)[0].state == "current"
    del state["installed"]["fw_info"]
    sweep.run(db, s)
    [p] = status.products(db)
    assert [d.state for d in p.devices] == ["failed"] and p.state == "failed"


def test_a_vendor_going_back_to_an_older_release_is_not_announced(env):
    s, db, state = env
    bmc(db)
    state["installed"]["fw_info"] = {"node-a": "0.9"}
    for latest in ("1.1", "1.0", "1.1", "1.2"):  # baseline, pulled, back, really new
        state["latest"]["Board X BMC"] = latest
        sweep.run(db, s)
    assert state["pushed"] == ["New firmware: Board X BMC"]  # for 1.2 only


def test_a_release_that_went_by_mail_is_not_sent_again_when_the_push_failed(env, monkeypatch):
    _, db, state = env
    for name, value in (("SMTP_HOST", "mail.example.test"), ("MAIL_FROM", "a@example.test")):
        monkeypatch.setenv(f"FIRMWATCH_{name}", value)
    monkeypatch.setenv("FIRMWATCH_MAIL_TO", "b@example.test")
    s = config.load()
    mailed = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a, **k: mailed.append(a[4]) or "sent")
    bmc(db)
    state["installed"]["fw_info"] = {"node-a": "0.9"}
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s)
    state["latest"]["Board X BMC"], state["push"] = "1.1", "failed: ConnectionError"
    sweep.run(db, s)
    sweep.run(db, s)
    assert mailed == ["Firmwatch: 1 new firmware release"]
    # the alert names the product for the phone, and the mail is kept in the history
    pid = db.one("SELECT id FROM products")["id"]
    assert state["sent_with"]["open"] == f"products/{pid}"
    assert state["sent_with"]["db"] is db and state["sent_with"]["common"] is s.common
    client = TestClient(create_app(s, db), base_url=BASE)
    kept = client.get("/api/v1/notifications").json()["items"]
    assert [n["title"] for n in kept] == ["Firmwatch: 1 new firmware release"]
    assert "Firmwatch: 1 new firmware release" in client.get("/notifications").text


def test_an_optional_group_that_did_not_match_is_skipped():
    page = "<p>Release 7.2.2</p><p>Release notes</p>"
    assert sweep.sources.pattern(page, r"Release(?: (\d[\d.]*))?", "dotted") == "7.2.2"


def test_applying_a_form_with_the_same_query_keeps_its_devices(env):
    s, db, state = env
    pid = bmc(db)
    db.run("UPDATE products SET query = ? WHERE id = ?", "a\nb", pid)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["a\nb"] = {"node-a": "1.0"}
    sweep.run(db, s)
    rev = db.one("SELECT rev FROM products WHERE id = ?", pid)["rev"]
    store.change(db, pid, rev, {"query": "a\r\nb", "name": "Board Y BMC"})
    assert [d.name for d in status.products(db)[0].devices] == ["node-a"]


def test_a_fresh_start_with_no_products_runs_no_check(env, monkeypatch):
    """The start-up catch-up skips an empty database, so a new install's Runs page does not
    open on a failed check; once a product exists, a missed check still runs at start."""
    s, db, _ = env
    started = []
    monkeypatch.setattr(web.scheduler, "start", lambda *a, **k: None)
    monkeypatch.setattr(web.threading, "Thread", lambda **k: started.append(k) or _NoThread())
    create_app(s, db, start_scheduler=True)
    assert not started
    bmc(db)
    create_app(s, db, start_scheduler=True)
    assert len(started) == 1


class _NoThread:  # pylint: disable=too-few-public-methods
    def start(self):
        pass


class FakeFile:
    """A vendor's file as ``net.open_public`` hands it back."""

    def __init__(self, url, body, disposition=""):
        self.url, self.body, self.headers = url, body, {"Content-Disposition": disposition}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def geturl(self):
        return self.url

    def read(self, n):
        chunk, self.body = self.body[:n], self.body[n:]
        return chunk


@pytest.fixture
def vendor(monkeypatch):
    """Files by address; a missing one fails as a vendor's 404 would."""
    served, asked = {}, []

    def open_public(url, referer="", timeout=30, deadline=None):  # pylint: disable=unused-argument
        asked.append(url)
        if url not in served:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return FakeFile(url, *served[url])

    monkeypatch.setattr(sweep.files.net, "open_public", open_public)
    return served, asked


def test_a_new_version_s_file_is_kept_once_and_every_version_stays(env, vendor):
    s, db, state = env
    served, asked = vendor
    store.add(
        db,
        product(
            name="Router",
            reader="mikrotik",
            url="https://vendor.example/feed",
            file="https://dl.vendor.example/{version}/fw-{version}.npk",
        ),
    )
    served["https://dl.vendor.example/7.1/fw-7.1.npk"] = (b"one",)
    served["https://dl.vendor.example/7.2/fw-7.2.npk"] = (b"two" * 500_000,)
    state["latest"]["Router"] = "7.1"
    sweep.run(db, s)
    sweep.run(db, s)  # already kept: not fetched again
    state["latest"]["Router"] = "7.2"
    sweep.run(db, s)
    kept = db.all("SELECT * FROM files ORDER BY version")
    assert [(f["version"], f["name"], f["size"]) for f in kept] == [
        ("7.1", "fw-7.1.npk", 3),
        ("7.2", "fw-7.2.npk", 1_500_000),
    ]
    assert len(asked) == 2
    assert sweep.files.path(s.common.db_path.parent, kept[1]).read_bytes() == b"two" * 500_000


def test_a_file_pattern_picks_the_link_off_the_vendor_page(env, vendor, monkeypatch):
    s, db, state = env
    served, _ = vendor
    page = (
        '<a href="/fw/drive_e2mu300.zip">old</a>'
        '<a href="/fw/drive_e2mu400.zip?x=1&amp;y=2">new</a>'
    )
    monkeypatch.setattr(sweep.files.sources, "fetch", lambda url: page)
    store.add(
        db,
        product(
            name="Drive",
            reader="pattern",
            pattern=r"E2MU\d+",
            url="https://vendor.example/fw/",
            file="drive_{version}",
        ),
    )
    served["https://vendor.example/fw/drive_e2mu400.zip?x=1&y=2"] = (
        b"zip",
        "attachment; filename*=UTF-8''drive%20E2MU400.zip",
    )
    state["latest"]["Drive"] = "E2MU400"
    sweep.run(db, s)
    [f] = db.all("SELECT * FROM files")
    assert (f["version"], f["name"]) == ("E2MU400", "drive_E2MU400.zip")


def test_one_file_pattern_timeout_does_not_stop_other_downloads(env, vendor, monkeypatch):
    s, db, state = env
    served, _ = vendor
    for name, rule in (("First", "fw_{version}"), ("Next", BASE + "/next")):
        store.add(db, product(name=name, reader="mikrotik", url=BASE, file=rule))
        state["latest"][name] = "1.2"
    served[BASE + "/next"] = (b"firmware",)
    monkeypatch.setattr(sweep.sources, "fetch", lambda url: '<a href="fw_1.2">File</a>')
    calls = []

    def timeout(args, **kwargs):
        calls.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    sweep.run(db, s)
    assert calls == [sweep.sources.SEARCH_SECONDS]
    why = db.one("SELECT file_error FROM products WHERE name = 'First'")["file_error"]
    assert "file pattern took over" in why
    assert db.one("SELECT product FROM files")["product"] == "Next"


def test_a_supermicro_file_pattern_picks_the_matching_download_button(env, vendor, monkeypatch):
    s, db, state = env
    served, asked = vendor
    page = """
        <dt>File Name:</dt><dd>BMC_BOARD_20260101_01.00.00_STDsp.zip</dd>
        <button onclick="downloadFirmware('firmware', '100');">Download</button>
        <dt>File Name:</dt><dd>BMC_BOARD_20260921_01.09.04_STDsp.zip</dd>
        <button onclick="downloadFirmware('firmware', '200');">Download</button>
    """
    monkeypatch.setattr(sweep.files.sources, "fetch", lambda url: page)
    store.add(
        db,
        product(
            name="Board BMC",
            reader="supermicro",
            component="bmc",
            url="https://vendor.example/bmc",
            file="BMC_.*{version}",
        ),
    )
    url = "https://vendor.example/support/resources/getfile.php?SoftwareItemID=200"
    served[url] = (b"zip", 'attachment; filename="BMC_BOARD_20260921_01.09.04_STDsp.zip"')
    state["latest"]["Board BMC"] = "01.09.04"
    sweep.run(db, s)
    [f] = db.all("SELECT * FROM files")
    assert (f["version"], f["name"]) == ("01.09.04", "BMC_BOARD_20260921_01.09.04_STDsp.zip")
    assert asked == [url]


def test_a_failed_fetch_keeps_nothing_shows_why_and_is_tried_again(env, vendor):
    s, db, state = env
    served, asked = vendor
    pid = store.add(
        db,
        product(
            name="Router",
            reader="mikrotik",
            url="https://vendor.example/feed",
            file="https://dl.vendor.example/{version}.npk",
        ),
    )
    state["latest"]["Router"] = "7.1"
    run_id = sweep.run(db, s)
    assert db.one("SELECT file_error FROM products WHERE id = ?", pid)["file_error"] == "HTTP 404"
    files = db.one("SELECT * FROM run_sources WHERE run_id = ? AND name = ?", run_id, sweep.FILES)
    assert files["count"] is None and files["error"]
    assert not list((s.common.db_path.parent / "files").glob("**/*.part"))
    served["https://dl.vendor.example/7.1.npk"] = (b"fw",)
    sweep.run(db, s)
    assert len(asked) == 2
    assert db.one("SELECT file_error FROM products WHERE id = ?", pid)["file_error"] is None
    assert db.one("SELECT COUNT(*) AS n FROM files")["n"] == 1


def test_upload_download_and_a_name_that_cannot_leave_its_folder(env, monkeypatch):
    s, db, _ = env
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    client = TestClient(create_app(s, db), base_url=BASE)
    pid = store.add(db, product(name="Board", reader="none"))
    sent = client.post(
        f"/products/{pid}/files",
        data={"version": "2.8a", **db.one("SELECT rev, instance FROM products")},
        files={"file": ("../../etc/BIOS 2.8a.zip", b"bios", "application/zip")},
        follow_redirects=False,
    )
    assert sent.status_code == 303
    [f] = db.all("SELECT * FROM files")
    assert (f["name"], f["origin"], f["version"]) == ("BIOS_2.8a.zip", "upload", "2.8a")
    assert "BIOS_2.8a.zip" in client.get("/files").text
    got = client.get(f"/files/{f['id']}/{f['name']}")
    assert got.content == b"bios" and "attachment" in got.headers["content-disposition"]
    # A kept firmware file is a download, not a picture: no cache header of the app's own.
    assert "cache-control" not in got.headers and got.headers["etag"]
    assert client.get(f"/files/{f['id']}/other.zip").status_code == 404
    # a browser gets the shared 404 page, with the way back to the files
    lost = client.get(f"/files/{f['id']}/other.zip", headers={"Accept": "text/html"})
    assert lost.status_code == 404 and "That file is not kept here." in lost.text
    assert 'href="/files"' in lost.text
    assert client.post(f"/products/{pid}/files", data={"version": ""}).status_code == 400
    store.remove(db, pid, 1, store.confirmation(db, pid)["proof"])
    assert "Removed products" in client.get("/files").text  # every version is kept
    kept = sweep.files.path(s.common.db_path.parent, f)
    assert client.post(f"/files/{f['id']}/delete", follow_redirects=False).status_code == 303
    assert not kept.exists() and not kept.parent.exists() and not db.all("SELECT * FROM files")
    assert client.post(f"/files/{f['id']}/delete").status_code == 404


@pytest.mark.parametrize(
    "file",
    [
        "https://user:pw@dl.example/{version}.bin",  # a credential in the address
        "fw_(unclosed",  # not a regular expression
    ],
)
def test_a_file_setting_that_cannot_work_is_refused(env, file):
    _, db, _ = env
    with pytest.raises(store.Refused):
        store.add(
            db,
            product(name="X", reader="mikrotik", url="https://v.example/", file=file),
        )


def test_a_skipped_version_is_not_behind_until_a_newer_one_comes(env, monkeypatch):
    s, db, state = env
    pid = bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"node-a": "1.0", "node-b": "1.0"}
    check = sweep.run
    check(db, s)
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    client = TestClient(create_app(s, db), base_url=BASE)

    def shown(action):
        page = client.get("/").text
        markup = page.split(f'action="/products/{pid}/{action}"', 1)[1].split("</form>", 1)[0]
        return dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', markup))

    form = shown("skip")
    assert client.post(f"/products/{pid}/skip", data=form | {"reason": " "}).status_code == 400
    sent = client.post(
        f"/products/{pid}/skip",
        data=form | {"reason": "not worth an outage"},
        follow_redirects=False,
    )
    assert sent.status_code == 303
    [p] = status.products(db)
    assert [(d.name, d.state) for d in p.devices] == [
        ("node-a", "skipped"),
        ("node-b", "behind"),
    ]
    assert "not worth an outage" in client.get("/").text
    assert "firmwatch_devices_behind 1" in client.get("/metrics").text
    stale = client.post(f"/products/{pid}/skip", data=form | {"reason": "overwritten"})
    assert stale.status_code == 409 and "not worth an outage" in client.get("/").text
    undo = shown("unskip")
    assert (
        client.post(f"/products/{pid}/unskip", data=undo, follow_redirects=False).status_code == 303
    )
    assert [d.state for d in status.products(db)[0].devices] == ["behind", "behind"]
    client.post(f"/products/{pid}/skip", data=form | {"reason": "later"})
    assert client.post(f"/products/{pid}/unskip", data=undo).status_code == 409
    assert status.products(db)[0].devices[0].skip == "later"
    state["latest"]["Board X BMC"] = "1.2"  # a skip covers one version only
    check(db, s)
    assert client.post(f"/products/{pid}/skip", data=form | {"reason": "old"}).status_code == 409
    assert [d.state for d in status.products(db)[0].devices] == ["behind", "behind"]
    old = shown("skip")
    store.remove(db, pid, int(old["rev"]), store.confirmation(db, pid)["proof"])
    assert bmc(db) == pid
    check(db, s)
    assert client.post(f"/products/{pid}/skip", data=old | {"reason": "reused"}).status_code == 409


def test_an_exporter_placeholder_is_not_an_installed_version(monkeypatch):
    class Answer:
        @staticmethod
        def json():
            series = [{"metric": {"fw": "fw-a", "v": "undefined"}}]
            return {"status": "success", "data": {"result": series}}

    monkeypatch.setattr(sweep.installed.net, "request", lambda *a, **k: Answer())
    with pytest.raises(ValueError, match="set to a version"):
        sweep.installed.read("http://prometheus.example.test", "q", "fw", "v")


def test_a_version_set_by_hand_holds_only_while_the_source_reads_the_old_one(env, monkeypatch):
    s, db, state = env
    pid = bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"host-a disk0": "1.0"}
    check = sweep.run
    check(db, s)
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    client = TestClient(create_app(s, db), base_url=BASE)
    page = client.get("/").text
    assert "host-a" in page and "disk0" in page and "Already on 1.1" in page
    form = dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', page))
    assert client.post(f"/products/{pid}/installed", data=form | {"reason": ""}).status_code == 400
    client.post(f"/products/{pid}/installed", data=form | {"reason": "flashed live, log 12"})
    [d] = status.products(db)[0].devices
    assert (d.host, d.part, d.installed, d.state) == ("host-a", "disk0", "1.1", "current")
    assert "flashed live, log 12" in client.get("/").text
    state["installed"]["fw_info"] = {"host-a disk0": "1.0.5"}  # the source moved: trust it again
    check(db, s)
    [d] = status.products(db)[0].devices
    assert (d.installed, d.state, d.by_hand) == ("1.0.5", "behind", "")
    old = client.post(f"/products/{pid}/installed/undo", data={"device": "host-a disk0"})
    assert old.status_code == 409


def test_the_latest_version_can_come_from_a_prometheus_label(env, monkeypatch):
    """A vendor that lists its releases only on the device: an exporter labels them."""
    s, db, state = env
    store.add(
        db,
        product(
            name="Hub",
            reader="prometheus",
            query="hub_firmware_info",
            device_label="hub",
            version_label="installed",
        ),
    )
    asked = []

    def latest(_url, query, scheme):
        asked.append((query, scheme))
        return "3.9.9"

    monkeypatch.setattr(sweep.installed, "latest", latest)
    state["installed"]["hub_firmware_info"] = {"hub-a": "3.9.5"}
    sweep.run(db, s)
    [p] = status.products(db)
    assert asked == [("hub_firmware_info", "dotted")]
    assert p.row["latest"] == "3.9.9" and p.state == "behind"


def test_the_prometheus_latest_reader_takes_the_newest_label_and_fails_on_none(monkeypatch):
    seen = {}

    class Answer:
        def __init__(self, labels):
            self.labels = labels

        def json(self):
            return {"status": "success", "data": {"result": [{"metric": m} for m in self.labels]}}

    def request(_method, _url, params, **_k):
        return Answer(seen[params["query"]])

    monkeypatch.setattr(sweep.installed.net, "request", request)
    seen["q"] = [{"latest": "3.9.9"}, {"latest": "3.10.0"}, {"latest": "undefined"}, {}]
    assert sweep.installed.latest("http://prometheus.example.test", "q", "dotted") == "3.10.0"
    seen["q"] = [{"latest": "unknown"}]
    with pytest.raises(ValueError):
        sweep.installed.latest("http://prometheus.example.test", "q", "dotted")


def test_new_releases_and_compact_mail_include_outstanding_products(env, monkeypatch):
    _, db, state = env
    monkeypatch.setattr(sweep.mail, "CLIPPED", 1)
    for name, value in (("SMTP_HOST", "mail.example.test"), ("MAIL_FROM", "a@example.test")):
        monkeypatch.setenv(f"FIRMWATCH_{name}", value)
    monkeypatch.setenv("FIRMWATCH_MAIL_TO", "b@example.test")
    s = config.load()
    mailed = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a, **k: mailed.append(a[5:7]) or "sent")
    bmc(db)  # behind from day one: never announced, so it is outstanding
    gateway = product(
        name="Gateway OS", reader="supermicro", component="bmc", url="https://vendor.example/gw"
    )
    store.add(db, gateway)  # no installed version: new, but nothing to compare
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    state["latest"] |= {"Board X BMC": "1.1", "Gateway OS": "2.0"}
    sweep.run(db, s)
    state["latest"]["Gateway OS"] = "2.1"
    sweep.run(db, s)
    assert len(mailed) == 1
    html, text = mailed[0]
    assert "New releases" in html and "Still outstanding" in html
    assert "2 items" in html and "Gateway OS" in html and "Board X BMC" in html
    assert text.index("Gateway OS") < text.index("Still outstanding:") < text.index("Board X BMC")
    new = {p.row["name"]: p.new for p in status.products(db)}
    assert new == {"Board X BMC": False, "Gateway OS": True}
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    page = TestClient(create_app(s, db), base_url=BASE).get("/").text
    assert "New, no installed version to compare" in page and "Gateway OS" in page
    assert page.count('badge ok">New') == 1


def test_release_notes_keep_only_changes_quoted_from_the_vendor_texts(env, monkeypatch):
    _, db, state = env
    monkeypatch.setenv("FIRMWATCH_LLM_URL", "http://llm.example.test/v1")
    s = config.load()
    pid = bmc(db)
    state["latest"]["Board X BMC"] = "1.2"
    state["installed"]["fw_info"] = {"node-a": "1.2"}
    readme = (
        b"Board X BMC 1.2\r\nInstall with the flash tool.\r\nFixed fan speed after a reboot.\r\n"
    )
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as z:
        z.writestr("pkg/Readme.txt", readme)
        z.writestr("pkg/firmware.bin", b"\x00" * 64)
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    files.save(
        db, s.common.db_path.parent, p, "1.2", "boardx-1.2.zip", "vendor", [package.getvalue()]
    )
    page = "<html><script>x</script><p>Version 1.2 adds Redfish event logs.</p></html>"
    monkeypatch.setattr(notes.sources, "fetch", lambda url: page)
    asked = []

    def answer(_db, _model, prompt, *_a, **_k):
        asked.append(prompt)
        return {
            "changes": [
                {
                    "change": "Fan speed is right after a reboot.",
                    "quote": "Fixed fan speed after  a reboot",
                },
                {"change": "Adds Redfish event logs.", "quote": "adds Redfish event logs"},
                {"change": "Doubles the speed.", "quote": "twice as fast"},  # not in any text
            ]
        }

    monkeypatch.setattr(notes.llm_cache, "ask", answer)
    sweep.run(db, s, notify_on=False)
    sweep.run(db, s, notify_on=False)  # a version with notes is not asked again
    assert len(asked) == 1 and "Readme.txt" in asked[0] and "firmware.bin" not in asked[0]
    got = notes.for_page(db)[(pid, "1.2")]
    assert [c["change"] for c in got["changes"]] == [
        "Fan speed is right after a reboot.",
        "Adds Redfish event logs.",
    ]
    assert [t["label"] for t in got["texts"]] == ["Vendor page", "boardx-1.2.zip › pkg/Readme.txt"]
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    body = TestClient(create_app(s, db), base_url=BASE).get("/files").text
    assert "2 changes" in body and "twice as fast" not in body


def test_a_release_notes_page_is_read_and_setting_one_writes_the_notes_again(env, monkeypatch):
    _, db, state = env
    pid = bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    monkeypatch.setenv("FIRMWATCH_LLM_URL", "http://llm.example.test/v1")
    s = config.load()
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    files.save(db, s.common.db_path.parent, p, "1.0", "fw.bin", "upload", [b"\x00"])
    page = "https://vendor.example.test/notes/1.0.txt"
    fetched: list[str] = []

    def fetch(url):
        fetched.append(url)
        return "What's new in 1.0: *) fan - fix noise" if url == page else ""

    monkeypatch.setattr(notes.sources, "fetch", fetch)
    answer = {"changes": [{"change": "Quieter fan.", "quote": "fan - fix noise"}]}
    monkeypatch.setattr(notes.llm_cache, "ask", lambda *a, **k: answer)
    sweep.run(db, s, notify_on=False)
    assert not notes.for_page(db)[(pid, "1.0")]["changes"]  # nothing said what changed
    rev = db.one("SELECT rev FROM products WHERE id = ?", pid)["rev"]
    store.change(db, pid, rev, {"notes_url": "https://vendor.example.test/notes/{version}.txt"})
    sweep.run(db, s, notify_on=False)
    assert page in fetched
    got = notes.for_page(db)[(pid, "1.0")]
    assert [c["change"] for c in got["changes"]] == ["Quieter fan."]
    assert "Release notes page" in [t["label"] for t in got["texts"]]
    with pytest.raises(store.Refused):
        store.change(db, pid, rev + 1, {"notes_url": "ftp://vendor.example.test/notes"})


def test_the_updates_count_is_one_per_device_behind(env, monkeypatch):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"node-a": "1.0", "node-b": "1.0", "node-c": "1.1"}
    sweep.run(db, s, notify_on=False)
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    page = TestClient(create_app(s, db), base_url=BASE).get("/").text
    assert 'Updates <b class="num">2</b>' in page


def test_no_model_means_no_notes_and_a_failed_call_is_asked_again(env, monkeypatch):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.0"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    p = db.one("SELECT * FROM products")
    files.save(db, s.common.db_path.parent, p, "1.0", "notes.txt", "upload", [b"1.0 fixes boot"])
    monkeypatch.setattr(notes.sources, "fetch", lambda url: "")
    calls = []
    monkeypatch.setattr(notes.llm_cache, "ask", lambda *a, **k: calls.append(1))
    sweep.run(db, s, notify_on=False)
    assert not calls and not notes.for_page(db)  # FIRMWATCH_LLM_URL unset: the model is off
    monkeypatch.setenv("FIRMWATCH_LLM_URL", "http://llm.example.test/v1")
    s = config.load()
    sweep.run(db, s, notify_on=False)
    sweep.run(db, s, notify_on=False)
    assert len(calls) == 2 and not notes.for_page(db)  # no answer is stored, so asked again


def test_the_phone_reads_what_the_pages_show(env):
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"node-a slot1": "1.0", "node-b": "1.1"}
    sweep.run(db, s, notify_on=False)
    client = TestClient(create_app(s, db), base_url=BASE)

    got = client.get("/api/v1/updates").json()
    assert got["devices_behind"] == 1 and got["new"] == []
    (board,) = got["behind"]
    assert (board["state_label"], board["tone"], board["latest"]) == ("Behind", "bad", "1.1")
    assert board["first_seen_at"].endswith("Z") and board["url"] == "https://vendor.example/bmc"
    assert [
        (d["host"], d["part"], d["installed"], d["state_label"], d["tone"])
        for d in board["devices"]
    ] == [
        ("node-a", "slot1", "1.0", "Behind", "bad"),
        ("node-b", "", "1.1", "Up to date", "ok"),
    ]

    page = client.get("/api/v1/products").json()
    assert page["total"] == 1 and page["items"] == [board]
    assert client.get("/api/v1/products?page=x").json() == {
        "error": "Page must be a whole number from 1."
    }
    assert client.get("/api/v1/status").json()["name"] == "firmwatch"
    assert client.get("/api/v1/runs").json()["total"] == 1
    token = "ab" * 32  # the one write: a phone adds and removes itself for alerts
    assert (
        client.put(f"/api/v1/devices/{token}", json={"environment": "sandbox"}).status_code == 204
    )
    assert client.delete(f"/api/v1/devices/{token}").status_code == 204


@pytest.mark.usefixtures("env")
def test_push_test_says_when_no_phone_is_signed_up(capsys):
    from firmwatch.__main__ import main  # pylint: disable=import-outside-toplevel

    assert main(["push-test"]) == 0
    assert capsys.readouterr().out.startswith("No alert sent")


def test_design_files_are_asked_for_by_version_and_kept_by_the_browser(env):
    s, db, _ = env
    client = TestClient(create_app(s, db), base_url=BASE)
    assert 'href="/design/app.css?v=' in client.get("/").text
    got = client.get(
        "/design/app.css?v=1.2.3"
    )  # a released version; an unreleased one is asked for
    assert got.headers["cache-control"] == "private, max-age=31536000, immutable"
    again = client.get("/design/app.css?v=1.2.3", headers={"If-None-Match": got.headers["etag"]})
    assert again.status_code == 304


def test_the_mail_s_one_button_opens_the_updates_page_and_the_mail_records_nothing(
    env, monkeypatch
):
    s, db, state = env
    for name, value in (("SMTP_HOST", "mail.example.test"), ("MAIL_FROM", "a@example.test")):
        monkeypatch.setenv(f"FIRMWATCH_{name}", value)
    monkeypatch.setenv("FIRMWATCH_MAIL_TO", "b@example.test")
    s = config.load()
    mailed = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a, **k: mailed.extend(a[5:7]) or "sent")
    bmc(db)
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s)
    state["latest"]["Board X BMC"] = "1.1"
    sweep.run(db, s)
    for part in mailed:  # the HTML and the plain text say nothing of the sources
        assert "Board X BMC" in part and ": read" not in part and sweep.INSTALLED not in part
    assert "Skip" not in mailed[0] and "/mail/" not in mailed[0] and "Vendor page" in mailed[0]
    assert mailed[0].count("Open in Firmwatch") == 1
    [link] = re.findall(r'href="([^"]*/open\?[^"]*)"', mailed[0])
    client = TestClient(create_app(s, db), base_url=BASE, follow_redirects=False)

    def sent_to(agent):
        return client.get(html.unescape(link), headers={"user-agent": agent}).headers["location"]

    mobile = "/?fk_open=updates"
    assert sent_to("iPhone") == mobile
    assert 'href="firmwatch://open?path=updates"' in client.get(mobile).text
    for version in ("0.2.0", "0.3.0"):
        phone = {"user-agent": f"Firmwatch/{version} (9; iOS 27.2)"}
        assert client.get("/api/v1/status", headers=phone).status_code == 200
        assert sent_to("iPhone") == mobile and sent_to("Macintosh") == "/"


def test_a_skip_link_in_a_mail_already_sent_records_once_and_undo_puts_it_back(env, monkeypatch):
    _, db, state = env
    for name, value in (("SMTP_HOST", "mail.example.test"), ("MAIL_FROM", "a@example.test")):
        monkeypatch.setenv(f"FIRMWATCH_{name}", value)
    monkeypatch.setenv("FIRMWATCH_MAIL_TO", "b@example.test")
    s = config.load()
    mailed = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a, **k: mailed.append(a[5]) or "sent")
    pid = bmc(db)
    state["installed"]["fw_info"] = {"node-a": "1.0", "node-b": "1.0"}
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s)
    state["latest"]["Board X BMC"] = "1.1"
    sweep.run(db, s)
    since = db.one("SELECT latest_since FROM products WHERE id = ?", pid)["latest_since"]
    link = pages.mail_link(db, s.common, "/mail/skip", product=pid, since=since, version="1.1")
    monkeypatch.setattr(sweep, "run", lambda *a, **k: None)
    client = TestClient(create_app(s, db), base_url=BASE)
    skips = "SELECT device, reason FROM skips WHERE product_id = ? ORDER BY device"

    assert "Skipped 1.1" not in client.get(link).text and not db.all(skips, pid)  # not a press
    press = {"sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate"}
    press |= {"sec-fetch-dest": "document", "sec-fetch-user": "?1"}
    first = client.get(link, headers=press)
    assert "Skipped 1.1" in first.text and "Undo" in first.text
    assert [tuple(r) for r in db.all(skips, pid)] == [
        ("node-a", "Skipped from the mail."),
        ("node-b", "Skipped from the mail."),
    ]
    # a reason typed on the page since is not replaced by a second press, nor removed by Undo
    db.run("UPDATE skips SET reason = ? WHERE device = ?", "Waiting for the fan fix.", "node-b")
    saved = db.all("SELECT saved FROM skips ORDER BY device")
    assert client.get(link, headers=press).status_code == 200
    assert db.all("SELECT saved FROM skips ORDER BY device") == saved
    fields = dict(re.findall(r'<input type="hidden" name="([^"]*)" value="([^"]*)"', first.text))
    fields = {html.unescape(k): html.unescape(v) for k, v in fields.items()} | {"undo": "1"}
    back = client.post("/mail/skip", data=fields, headers={"origin": BASE})
    assert "Counted as behind again" in back.text
    assert [tuple(r) for r in db.all(skips, pid)] == [("node-b", "Waiting for the fan fix.")]
    assert client.get(link.replace("version=1.1", "version=9.9"), headers=press).status_code == 400
    # an Undo that is not this press's own does nothing; nor a link for another reading of 1.1
    again = client.post("/mail/skip", data=fields, headers={"origin": BASE})
    assert "Nothing to undo" in again.text and len(db.all(skips, pid)) == 1
    db.run("UPDATE products SET latest_since = ? WHERE id = ?", "2020-01-01 00:00:00", pid)
    assert "Nothing skipped" in client.get(link, headers=press).text
    assert len(db.all(skips, pid)) == 1


def test_devices_command_prints_what_the_devices_page_shows(env, capsys):
    from firmwatch.__main__ import main  # pylint: disable=import-outside-toplevel

    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "01.08.05"
    state["installed"]["fw_info"] = {"node-a": "01.08.03"}
    sweep.run(db, s)
    store.add(db, product(name="Printer", reader="none", installed="2.0"))
    assert main(["devices"]) == 0
    assert (
        capsys.readouterr().out
        == "Board X BMC\tnode-a\t01.08.03\t01.08.05\tbehind\nPrinter\t\t2.0\t\tnot-read\n"
    )
    assert main(["devices", "No such product"]) == 1

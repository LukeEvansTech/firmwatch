"""Browser confirmation guards the product and its records, even if an ID is reused."""

import re

import pytest
from fastapi.testclient import TestClient
from fieldkit import runs
from firmwatch import config
from firmwatch import db as store
from firmwatch import files
from firmwatch.web import create_app
from test_app import BASE, bmc, product


def removal_fields(client, product_id):
    page = client.get(f"/products/{product_id}/remove")
    assert page.status_code == 200
    return dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', page.text))


def test_confirmed_device_count_includes_a_manually_entered_version(tmp_path):
    db = store.open_db(tmp_path / "firmwatch.db")
    pid = store.add(db, product(name="Printer", reader="none", installed="2.0"))
    assert store.confirmation(db, pid)["devices"] == 1
    store.change(db, pid, 1, {"installed": ""})
    assert store.confirmation(db, pid)["devices"] == 0


def test_live_checks_update_status_and_results_but_leave_the_forms_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    settings = config.load()
    db = store.open_db(settings.common.db_path)
    pid = bmc(db)
    db.run("UPDATE products SET latest = '1.2' WHERE id = ?", pid)
    db.run("INSERT INTO devices VALUES (?, 'router', '1.0')", pid)
    client = TestClient(create_app(settings, db), base_url=BASE)
    paths = ("/", "/products", "/devices", "/files")
    with runs.only(db):
        for path in paths:
            page = client.get(path).text
            latest = path + "?live=1" if path in ("/", "/files") else path
            assert f'data-runs-refresh="{latest}"' in page
            assert 'data-runs-panel="status"' in page and 'data-runs-panel="actions"' in page
            assert 'http-equiv="refresh"' not in page
        assert 'data-runs-panel="devices"' in client.get("/devices").text
        listing = client.get("/files").text
        assert 'data-runs-panel="files"' in listing and 'type="file"' not in listing
        assert f'href="/files?edit=1#p{pid}"' in listing
        uploads = client.get("/files?edit=1").text
        assert (
            "Reload Files" in uploads and 'type="file"' in uploads and 'value="1.2"' not in uploads
        )
        updates = client.get("/").text
        assert 'href="/?edit=1#behind"' in updates and 'name="reason"' not in updates
        edit = client.get("/?edit=1").text
        assert "Reload Updates" in edit and 'name="reason"' in edit
        assert "data-runs-refresh" not in client.get(f"/products/{pid}/remove").text
    for path in paths:
        page = client.get(path).text
        assert "data-runs-refresh" not in page and 'data-runs-panel="status"' in page

    assert 'name="reason"' in client.get("/").text
    assert 'value="1.2"' in client.get("/files").text


def test_refresh_after_a_check_keeps_skips_and_behind_in_one_readonly_panel(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    settings = config.load()
    db = store.open_db(settings.common.db_path)
    pid = bmc(db)
    db.run("UPDATE products SET latest = '1.2' WHERE id = ?", pid)
    db.run("INSERT INTO devices VALUES (?, 'router', '1.0')", pid)
    client = TestClient(create_app(settings, db), base_url=BASE)
    with runs.only(db):
        links = [
            re.search(r'data-runs-refresh="([^"]+)"', client.get(path).text)[1]
            for path in ("/", "/files")
        ]

    # FieldKit retains Refresh now after the final poll and protects panels with inputs.
    updates, listing = (client.get(link).text for link in links)
    assert 'aria-label="Devices behind"' in updates and 'name="reason"' not in updates
    assert 'name="file"' not in listing and f"/files?edit=1#p{pid}" in listing
    assert 'name="file"' in client.get("/files?edit=1").text
    assert 'name="reason"' in client.get("/?edit=1").text
    with db.tx() as connection:
        store.skip(connection, pid, "router", "1.2", "phone", "2026-12-17")
    refreshed = client.get(links[0]).text
    assert 'aria-label="Devices behind"' not in refreshed and "1 skipped" in refreshed
    assert 'aria-label="Skipped versions"' in refreshed and "phone" in refreshed
    for page in (updates, refreshed, client.get("/?edit=1").text):
        assert page.count('data-runs-panel="readings"') == 1
        assert 'data-runs-panel="new"' in page and 'data-runs-panel="corrections"' in page
        assert 'data-runs-panel="decisions"' not in page


def test_retained_install_form_checks_the_reading_and_the_product(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    settings = config.load()
    db = store.open_db(settings.common.db_path)
    pid = bmc(db)
    client = TestClient(create_app(settings, db), base_url=BASE)
    action = f"/products/{pid}/installed"

    def shown():
        page = client.get("/?edit=1").text
        form = page.split(f'action="{action}"', 1)[1].split("</form>", 1)[0]
        fields = dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', form))
        return fields | {"reason": "checked the console"}

    db.run("UPDATE products SET latest = '1.2' WHERE id = ?", pid)
    db.run("INSERT INTO devices VALUES (?, 'router', '1.0')", pid)
    with runs.only(db):
        first = shown()
        db.run("UPDATE devices SET installed = '1.1' WHERE product_id = ?", pid)
    assert client.post(action, data=first).status_code == 409
    second = shown()
    db.run("UPDATE products SET latest = '1.3' WHERE id = ?", pid)
    assert client.post(action, data=second).status_code == 409
    db.run("UPDATE products SET latest = '1.2' WHERE id = ?", pid)
    store.change(db, pid, 1, {"name": "Renamed"})
    assert client.post(action, data=second).status_code == 409
    store.remove(db, pid, 2, store.confirmation(db, pid)["proof"])
    assert bmc(db) == pid
    db.run("UPDATE products SET latest = '1.2' WHERE id = ?", pid)
    db.run("INSERT INTO devices VALUES (?, 'router', '1.1')", pid)
    assert client.post(action, data=second).status_code == 409
    assert not db.all("SELECT * FROM corrections")
    current = shown()
    assert client.post(action, data=current, follow_redirects=False).status_code == 303
    assert client.post(action, data=current).status_code == 409
    db.run("UPDATE products SET latest = '1.3' WHERE id = ?", pid)
    assert client.post(action, data=shown(), follow_redirects=False).status_code == 303
    section = client.get("/?edit=1").text.split('data-runs-panel="corrections"', 1)[1]
    assert "checked the console" in section and 'name="reason"' not in section
    saved = db.one("SELECT * FROM corrections")
    assert (saved["reads"], saved["installed"]) == ("1.1", "1.3")


def test_product_fetch_errors_are_on_issues_outside_the_preserved_form(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    settings = config.load()
    db = store.open_db(settings.common.db_path)
    pid = bmc(db)
    client = TestClient(create_app(settings, db), base_url=BASE)
    with runs.only(db):
        db.run("UPDATE products SET file_error = 'Download failed' WHERE id = ?", pid)
        page = client.get(f"/products?open={pid}").text
        form = page.split(f'action="/products/{pid}"', 1)[1].split("</form>", 1)[0]
        assert "Download failed" not in form
        # the failure is on Issues, in the part of the page a running check refreshes
        listed = client.get("/issues").text.split('data-runs-panel="issues"', 1)[1]
        assert "Board X BMC" in listed and "Download failed" in listed
        db.run("UPDATE products SET file_error = NULL WHERE id = ?", pid)
    assert "Download failed" not in client.get("/issues").text


def test_an_edit_form_changes_only_the_product_it_was_drawn_for(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    settings = config.load()
    db = store.open_db(settings.common.db_path)
    pid = bmc(db)
    client = TestClient(create_app(settings, db), base_url=BASE)

    def shown():
        page = client.get("/products").text
        form = page.split(f'action="/products/{pid}"', 1)[1].split("</form>", 1)[0]
        return dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', form))

    def rows():
        return [tuple(r) for r in db.all("SELECT * FROM products")]

    def save(fields, name):
        sent = fields | {"name": name}
        return client.post(f"/products/{pid}", data=sent, follow_redirects=False).status_code

    old = shown()
    store.remove(db, pid, 1, store.confirmation(db, pid)["proof"])
    assert bmc(db) == pid  # SQLite has reused the id and revision 1
    current, before = shown(), rows()
    assert old["rev"] == current["rev"] == "1"
    without = {k: v for k, v in current.items() if k != "instance"}
    for stale in (old, without, without | {"instance": ""}, current | {"rev": "2"}):
        assert save(stale, "From an old tab") == 409
        assert rows() == before

    assert save(current, "Renamed") == 303
    saved = db.one("SELECT name, rev, instance FROM products")
    assert tuple(saved) == ("Renamed", 2, current["instance"])
    assert save(current, "Renamed again") == 409
    assert save(shown(), "Renamed again") == 303
    assert db.one("SELECT name FROM products")["name"] == "Renamed again"


def test_upload_requires_the_product_instance_and_revision_seen_on_the_form(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    settings = config.load()
    db = store.open_db(settings.common.db_path)
    pid = bmc(db)
    client = TestClient(create_app(settings, db), base_url=BASE)
    page = client.get("/files").text
    fields = dict(re.findall(r'type="hidden" name="(instance|rev)" value="([^"]*)"', page))
    assert fields == dict(db.one("SELECT instance, CAST(rev AS TEXT) AS rev FROM products"))
    fields["version"] = "1.2"

    def submit():
        return client.post(f"/products/{pid}/files", data=fields, files={"file": ("fw.bin", b"x")})

    store.change(db, pid, 1, {"name": "Renamed"})
    assert submit().status_code == 409
    store.remove(db, pid, 2, store.confirmation(db, pid)["proof"])
    assert bmc(db) == pid
    assert submit().status_code == 409
    assert not db.all("SELECT * FROM files")


def test_an_edit_during_a_large_upload_cannot_redirect_the_file(tmp_path):
    db = store.open_db(tmp_path / "firmwatch.db")
    pid = bmc(db)
    row = db.one("SELECT * FROM products")

    def chunks():
        yield b"x"
        store.change(db, pid, 1, {"name": "Renamed"})

    with pytest.raises(store.Stale):
        files.save(db, tmp_path, row, "1.2", "fw.bin", "upload", chunks())
    assert not db.all("SELECT * FROM files")
    assert not list(files.root(tmp_path).iterdir())


def test_removing_a_product_needs_confirmation_of_the_same_record(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    s = config.load()
    db = store.open_db(s.common.db_path)
    pid = bmc(db)
    client = TestClient(create_app(s, db), base_url=BASE)
    path = f"/products/{pid}/remove"
    for unknown in (2**63, -(2**63) - 1):
        assert client.get(f"/products/{unknown}/remove").status_code == 404
    products = client.get("/products").text
    source = f"{path}?rev=1&instance=" + db.one("SELECT instance FROM products")["instance"]
    assert (
        f'href="{source.replace("&", "&amp;")}"' in products and f'action="{path}"' not in products
    )
    with runs.only(db):
        ask = client.get(source).text
        assert 'http-equiv="refresh"' not in ask
        assert "Board X BMC" in ask and "files are kept" in ask
        assert f'href="/products?open={pid}#p{pid}">Cancel' in ask
        assert "Board X BMC" in client.get(f"/products?open={pid}").text
    fields = removal_fields(client, pid)
    assert client.post(path, data={"rev": "1"}).status_code == 409
    assert (
        client.post(path, data=fields, headers={"Origin": "https://other.example"}).status_code
        == 403
    )
    db.run("INSERT INTO devices VALUES (?, 'router', 'v1')", pid)
    assert client.post(path, data=fields).status_code == 409
    before_read = removal_fields(client, pid)
    db.run("UPDATE products SET latest = '1.2' WHERE id = ?", pid)
    assert client.post(path, data=before_read).status_code == 409
    changed = removal_fields(client, pid)
    store.change(db, pid, 1, {"name": "New name"})
    assert client.get(source).status_code == 409
    assert client.post(path, data=changed).status_code == 409
    now = removal_fields(client, pid)
    assert client.post(path, data=now, follow_redirects=False).status_code == 303
    assert not db.all("SELECT * FROM devices")
    assert client.post(path, data=now).status_code == 409
    assert client.get(path).status_code == 404
    assert bmc(db) == pid  # SQLite has reused the id and revision 1
    assert client.get(source).status_code == 409
    assert client.post(path, data=fields).status_code == 409
    assert db.one("SELECT name FROM products")["name"] == "Board X BMC"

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
            assert f'data-runs-refresh="{path}"' in page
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

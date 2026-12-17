"""Browser confirmation guards the product and its records, even if an ID is reused."""

import re

from fastapi.testclient import TestClient
from fieldkit import runs
from firmwatch import config
from firmwatch import db as store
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


def test_removing_a_product_needs_confirmation_of_the_same_record(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("FIRMWATCH_PUBLIC_URL", BASE)
    s = config.load()
    db = store.open_db(s.common.db_path)
    pid = bmc(db)
    client = TestClient(create_app(s, db), base_url=BASE)
    path = f"/products/{pid}/remove"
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

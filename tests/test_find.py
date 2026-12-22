"""The search box above each list. Every row is on the page, so the script hides the ones that
lack a typed word; ``data-q`` is what it reads. Every product and device is invented."""

import html
import re

from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import files
from firmwatch.web import create_app
from test_app import env, product  # noqa: F401  # pylint: disable=unused-import
from test_phone import invented


def words(page):
    return [html.unescape(q) for q in re.findall(r'data-q="([^"]*)"', page)]


def test_each_list_has_a_search_over_its_own_rows(env):  # noqa: F811
    s, db, state = env
    empty = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    for path in ("/", "/devices", "/products", "/files"):
        assert "data-find=" not in empty.get(path).text, path
    invented(db, s, state)
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")
    for path, ids in (
        ("/", "new readings corrections"),
        ("/devices", "devices"),
        ("/products", "watched"),
        ("/files", "files"),
    ):
        page = client.get(path).text
        assert f'data-find="{ids}"' in page, path
        for name in ids.split():
            assert page.count(f'id="{name}"') == 1, (path, name)

    updates = words(client.get("/").text)
    assert "Board X BMC node-b 1.3.9 1.4.2" in updates
    # the reason a version was skipped or set by hand is searched, the buttons are not
    assert any("node-c" in q and "fan control" in q for q in updates)
    assert any("node-a sdb" in q and "Flashed live" in q for q in updates)
    assert not any("Skip this version" in q or "Undo" in q for q in updates)

    # a product with no device, and one with no file, is still found by its name
    assert "Label printer Not read" in words(client.get("/devices").text)
    assert "Label printer " in words(client.get("/files").text)
    assert any(q.startswith("Switch S24 ") for q in words(client.get("/products").text))

    # a latest version with only an older file kept is found too, with the form that uploads it
    board = db.one("SELECT * FROM products WHERE name = 'Board X BMC'")
    files.save(db, s.common.db_path.parent, board, "1.0", "old.bin", "upload", iter([b"x"]))
    page = client.get("/files").text
    assert f"Board X BMC {board['latest']}" in words(page)
    assert f"No file kept of {board['latest']} yet" in page
    files.save(
        db, s.common.db_path.parent, board, board["latest"], "new.bin", "upload", iter([b"y"])
    )
    assert "No file kept of" not in client.get("/files").text


def test_the_phone_s_products_are_searched_before_the_page_is_cut(env):  # noqa: F811
    s, db, state = env
    invented(db, s, state)
    for n in range(60):
        store.add(db, product(name=f"Aardvark {n}", reader="none"))
    store.add(db, product(name="Zoë's café router", reader="none"))
    client = TestClient(create_app(s, db), base_url="https://firmwatch.example.test")

    def found(q):
        got = client.get("/api/v1/products", params={"q": q}).json()
        assert got["total"] == len(got["items"])
        return [p["name"] for p in got["items"]]

    first = client.get("/api/v1/products").json()
    assert first["total"] == 68 and len(first["items"]) == 50
    assert "Zoë's café router" not in [p["name"] for p in first["items"]]
    assert found("CAFE zoe") == ["Zoë's café router"]
    assert found("node-b 1.3.9") == ["Board X BMC"]  # by a device and what it runs
    assert found("typed 7.2.0") == ["Switch S24"]  # by a version typed on its form
    assert found("fan control") == ["Board X BMC"]  # by the reason it was skipped
    assert not found("cafe node-b")
    assert not found("node-b skipped")  # node-c is: the words must be one device's

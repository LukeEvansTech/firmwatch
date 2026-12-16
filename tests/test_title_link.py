"""A product's name on Updates links to where a person installs the update."""

# pylint: disable=redefined-outer-name,unused-import  # pytest fixtures

import pytest
from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import sweep
from firmwatch.web import create_app
from test_app import BASE, bmc, env, product  # noqa: F401


def test_the_name_links_to_where_the_update_is_installed(env):  # noqa: F811
    s, db, state = env
    pid = bmc(db)
    state["latest"]["Board X BMC"] = "1.1"
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    sweep.run(db, s, notify_on=False)
    web = TestClient(create_app(s, db), base_url=BASE)
    assert "<b>Board X BMC</b></a>" not in web.get("/").text  # nowhere to go until one is given
    rev = db.one("SELECT rev FROM products WHERE id = ?", pid)["rev"]
    store.change(db, pid, rev, {"update_url": "http://device.example.test/"})
    row = db.one("SELECT latest, rev FROM products WHERE id = ?", pid)
    assert row["latest"] == "1.1"  # the reading still stands
    assert '<a href="http://device.example.test/"><b>Board X BMC</b></a>' in web.get("/").text
    for bad in (
        "javascript:alert(1)",
        "http://user:pw@device.example.test/",
        "http://[2001:db8::1/",
        "http://device.example.test:84433/",
    ):
        with pytest.raises(store.Refused):
            store.change(db, pid, row["rev"], {"update_url": bad})


def test_a_typed_version_links_to_the_form_that_changes_it(env):  # noqa: F811
    s, db, _ = env
    pid = store.add(db, product(name="Printer Y", reader="none", installed="1.0"))
    db.run("UPDATE products SET reader = 'pattern', latest = '1.1' WHERE id = ?", pid)
    page = TestClient(create_app(s, db), base_url=BASE)
    for path in ("/", "/devices"):
        assert f'<a href="/products?open={pid}#p{pid}">' in page.get(path).text

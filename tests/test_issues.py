"""The Issues page: every read that failed, in one place, and counted beside its tab. Every
device and product here is invented."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import re

from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import status, sweep
from firmwatch.web import create_app
from test_app import BASE, bmc, env, product  # noqa: F401  # pylint: disable=unused-import

PAGES = ("/", "/issues", "/devices", "/products", "/files", "/runs", "/notifications", "/settings")


def tab(page) -> str:
    """The Issues tab as the page draws it, its count included."""
    match = re.search(r'<a href="/issues"[^>]*>(.*?)</a>', page.text, re.S)
    assert match is not None, f"Missing Issues tab on {page.url.path}"
    return re.sub(r"\s+", " ", match[1])


def test_every_failed_read_is_on_issues_and_counted_beside_the_tab(env):  # noqa: F811
    s, db, state = env
    bmc(db)
    feed, file = "https://vendor.example/feed", "https://dl.vendor.example/{version}.npk"
    router = store.add(db, product(name="Router", reader="mikrotik", url=feed, file=file))
    state["latest"] |= {"Board X BMC": "1.2", "Router": ValueError("no version on the page")}
    sweep.run(db, s)  # the query answers nothing, and the Router's page has no version
    db.run("UPDATE products SET file_error = 'the vendor took too long' WHERE id = ?", router)

    found = [(i.product.row["name"], i.kind) for i in status.issues(status.products(db))]
    assert found == [("Board X BMC", "installed"), ("Router", "latest"), ("Router", "file")]

    client = TestClient(create_app(s, db), base_url=BASE)
    page = client.get("/issues")
    for words in (
        "Installed versions not read",
        "the query found no device with both labels",
        "Latest version not read",
        "no version on the page",
        "File not fetched",
        "the vendor took too long",
        f'href="/products?open={router}#p{router}"',
        f'href="/files#p{router}"',
    ):
        assert words in page.text
    for path in PAGES:
        page = client.get(path)
        assert tab(page) == 'Issues <b class="num">3</b>', path
        # the line under the bar says how the check went, and names no product
        for line in re.findall(r'<p class="status">.*?</p>', page.text, re.S):
            assert "Board X BMC" not in line and "Router" not in line, path
    assert "Last check" in client.get("/").text


def test_a_read_that_works_again_leaves_issues(env):  # noqa: F811
    s, db, state = env
    bmc(db)
    state["latest"]["Board X BMC"] = "1.2"
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "Installed versions not read" in client.get("/issues").text

    state["installed"]["fw_info"] = {"node-a": "1.2"}
    sweep.refresh_installed(db, s)
    page = client.get("/issues")
    assert "No issues" in page.text and "Installed versions not read" not in page.text
    assert tab(page) == "Issues"

"""Long names fit a phone: the classes that let the shared style sheet wrap them."""

import re

from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import files
from firmwatch.web import create_app
from test_app import BASE, env, product  # noqa: F401  # pylint: disable=unused-import


def test_a_products_badge_can_go_under_its_name(env):  # noqa: F811
    s, db, _ = env
    store.add(db, product(name="Board <X>", reader="none"))
    page = TestClient(create_app(s, db), base_url=BASE).get("/products").text
    row = r'<summary><span class="row"><span>Board &lt;X&gt;</span><span class="badge">'
    assert re.search(row + re.escape(store.READERS["none"]) + "</span></span></summary>", page)


def test_a_files_long_cells_take_the_whole_row(env):  # noqa: F811
    s, db, _ = env
    pid = store.add(db, product(name="Board X", reader="none"))
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    files.save(db, s.common.db_path.parent, p, "1.0", "fw_long_name.bin", "upload", [b"\0"])
    page = TestClient(create_app(s, db), base_url=BASE).get("/files").text
    for label in ("File", "Release notes", "Delete"):
        assert f'<td class="wide" data-label="{label}">' in page, label
    assert '<span class="title">Delete fw_long_name.bin for good</span></button>' in page

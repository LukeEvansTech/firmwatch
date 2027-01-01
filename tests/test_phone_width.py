"""Long names fit the page: short labels, and markup that lets the shared style sheet wrap them."""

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
    row = r'<summary><span class="row"><span class="named">.*<span>Board &lt;X&gt;</span></span>'
    row += r'<span class="badge">'
    assert re.search(
        row + re.escape(store.READERS["none"]) + "</span></span></summary>", page, re.S
    )


def test_a_files_long_cells_take_the_whole_row(env):  # noqa: F811
    s, db, _ = env
    pid = store.add(db, product(name="Board X", reader="none"))
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    files.save(db, s.common.db_path.parent, p, "1.0", "fw_long_name.bin", "upload", [b"\0"])
    page = TestClient(create_app(s, db), base_url=BASE).get("/files").text
    for label in ("File", "Release notes", "Delete"):
        assert f'<td class="wide" data-label="{label}">' in page, label


def test_a_forms_choices_fit_the_narrowest_phone():
    """At 320px a select shows about 25 characters of the chosen option."""
    labels = [c for _, _, _, _, choices in store.FORM for c in choices.values()]
    assert labels and [c for c in labels if len(c) > 25] == []


def test_the_files_table_can_narrow_to_a_tablet(env):  # noqa: F811
    s, db, _ = env
    pid = store.add(db, product(name="Board X", reader="none"))
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    for version, origin in (("1.0", "upload"), ("1.1", "vendor")):
        files.save(db, s.common.db_path.parent, p, version, "fw_a&b-1.bin", origin, [b"\0"])
    page = TestClient(create_app(s, db), base_url=BASE).get("/files").text
    # the name may break after each separator, and is still escaped
    assert page.count(">fw_<wbr />a&amp;b-<wbr />1.<wbr />bin</a>") == 2
    # the button is one short word on the page and names its file to a screen reader
    assert page.count('aria-label="Delete fw_a&amp;b-1.bin for good">Delete</button>') == 2
    # where a file came from shares the Kept cell: a column of its own does not fit
    assert "<th>From</th>" not in page
    for words in ("uploaded", "from vendor"):
        assert f'</time> <span class="muted">{words}</span></td>' in page, words
        assert re.search(rf'<tr data-q="[^"]* {words} ', page), f"the search finds {words}"

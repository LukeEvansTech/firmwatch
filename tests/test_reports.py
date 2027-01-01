"""The Reports page: each section's figures on a small invented fleet, and its empty words.
``tests/fixtures/phone/reports.json`` is the phone's exact answer to the same data; every
product, device and figure here is made up.

``FIXTURES=write python -m pytest tests/test_reports.py`` writes it again; format it with
Prettier afterwards."""

import datetime as dt
import functools
import json
import os

from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import reports, status
from firmwatch.web import create_app
from test_app import BASE, env, product  # noqa: F401  # pylint: disable=unused-import
from test_phone import FIXTURES, PATTERN, QUERY

NOW = dt.datetime(2026, 3, 18, 12, tzinfo=dt.timezone.utc)  # a Wednesday
MB = 1048576
# name, the product's own fields, latest version, when it was first read, why its check failed
PRODUCTS = [
    ("Board X BMC", {"query": "bmc_info"} | QUERY, "1.4.2", "2026-03-08 09:00:00", None),
    ("Drive D7 SSD", {"query": "disk_info"} | QUERY, "9.0.3", "2026-03-15 09:00:00", None),
    ("Switch S24", {"installed": "7.2.0"}, "7.2.0", "2025-11-01 09:00:00", None),
    ("Router R5", {"installed": "rolling"}, "5.6.1", "2026-02-20 09:00:00", None),
    ("Camera hub", {"installed": "2.0.1"}, "2.0.0", "2026-03-01 09:00:00", "HTTP 503"),
    ("Rack PDU network card", {"query": "pdu_info"} | QUERY, None, None, None),  # not checked yet
]
DEVICES = [
    ("Board X BMC", "node-a", "1.4.2"),
    ("Board X BMC", "node-b", "1.3.9"),
    ("Board X BMC", "node-c", "1.3.9"),  # skipped below
    ("Board X BMC", "node-d", "1.3.9"),
    ("Drive D7 SSD", "node-a sda", "9.0.3"),
    ("Drive D7 SSD", "node-a sdb", "9.0.1"),
    ("Rack PDU network card", "pdu-1", "3.0.4"),
]
# when each check started, and whether it read each product: the first is older than the window
CHECKS = [
    ("2026-02-10 06:00:00", {"Camera hub": False}),
    ("2026-03-01 06:00:00", {"Board X BMC": True, "Camera hub": True, "Router R5": False}),
    ("2026-03-10 06:00:00", {"Board X BMC": True, "Camera hub": False, "Router R5": True}),
    (
        "2026-03-17 06:00:00",
        {"Board X BMC": True, "Camera hub": False, "Router R5": True, "Drive D7 SSD": True},
    ),
]
FILES = [  # product, version, bytes, kept
    ("Router R5", "5.5.0", 1.5 * MB, "2026-02-24 08:00:00"),  # the week counting began
    ("Router R5", "5.6.0", 1.5 * MB, "2026-03-03 08:00:00"),
    ("Router R5", "5.6.0", 0.5 * MB, "2026-03-04 08:00:00"),  # a second file of one version
    ("Router R5", "5.6.1", 1.5 * MB, "2026-03-10 08:00:00"),
    ("Board X BMC", "1.4.2", 2048 * MB, "2026-03-10 08:00:00"),
    ("Old camera", "1.0", 3 * MB, "2026-03-12 08:00:00"),  # removed since: its files stay
    ("Drive D7 SSD", "9.0.3", 1 * MB, "2026-03-17 08:00:00"),  # the week in progress
]


def pid(db, name):
    row = db.one("SELECT id FROM products WHERE name = ?", name)
    return row and row["id"]


def check(db, started, read):
    """A check, what it read of each product, and the rows of its other reads."""
    run_id = db.run("INSERT INTO runs (started, status) VALUES (?, 'partial')", started)
    rows = [(name, None if ok else "HTTP 503") for name, ok in read.items()]
    # none of these names a product, so none is a vendor read, failed or not
    rows += [("Installed versions", "not read for Board X BMC"), ("Files", None)]
    rows += [("Release notes", "TimeoutError"), ("Old camera", "HTTP 404")]
    for name, error in rows:
        db.run(
            "INSERT INTO run_sources (run_id, name, count, error) VALUES (?, ?, ?, ?)",
            *(run_id, name, None if error else 1, error),
        )


def seeded(env):  # noqa: F811
    s, db, _ = env
    for name, more, latest, since, error in PRODUCTS:
        slug = name.lower().replace(" ", "-")
        store.add(db, product(name=name, url=f"https://vendor.example/{slug}", **PATTERN, **more))
        db.run(
            "UPDATE products SET latest = ?, latest_since = ?, error = ? WHERE name = ?",
            *(latest, since, error, name),
        )
    store.add(db, product(name="Label printer", reader="none", installed="1.0"))
    for name, device, installed in DEVICES:
        db.run(
            "INSERT INTO devices (product_id, device, installed) VALUES (?, ?, ?)",
            *(pid(db, name), device, installed),
        )
    db.run(
        "INSERT INTO skips (product_id, device, version, reason, saved)"
        " VALUES (?, 'node-c', '1.4.2', 'Waiting for the vendor to fix fan control.', ?)",
        *(pid(db, "Board X BMC"), "2026-03-09 08:00:00"),
    )
    for started, read in CHECKS:
        check(db, started, read)
    for n, (name, version, size, saved) in enumerate(FILES):
        db.run(
            "INSERT INTO files (product_id, product, version, name, size, sha256, origin, saved)"
            " VALUES (?, ?, ?, ?, ?, '', 'upload', ?)",
            *(pid(db, name), name, version, f"file-{n}.bin", int(size), saved),
        )
    return s, db


def section(db, title, now=NOW):
    return next(one for one in reports.build(db, now=now) if one["title"] == title)


def drawn(one):
    """What a section has to draw, whatever its kind."""
    if one["kind"] == "trend":
        return [p for panel in one["panels"] for p in panel["points"]]
    return one["items"] if one["kind"] == "stats" else one["rows"]


def test_the_tiles_count_every_device_once_by_where_it_stands(env):  # noqa: F811
    of = "of 11 devices"
    assert section(seeded(env)[1], "The fleet now")["items"] == [
        {"label": "Up to date", "value": "3", "note": of, "tone": "ok"},
        {"label": "Behind", "value": "3", "note": of, "tone": "bad"},
        {"label": "Skipped", "value": "1", "note": of},
        {"label": "Unknown", "value": "1", "note": of, "tone": "warn"},
        # these three only when a device is in them
        {"label": "Check failed", "value": "1", "note": of, "tone": "bad"},
        {"label": "Not checked yet", "value": "1", "note": of},
        {"label": "Not read", "value": "1", "note": of},
    ]


def test_a_fleet_with_nothing_behind_says_none_in_no_colour(env):  # noqa: F811
    _, db, _ = env
    store.add(db, product(name="Switch S24", url="https://vendor.example/s", **PATTERN))
    db.run("UPDATE products SET installed = '7.2.0', latest = '7.2.0'")
    assert section(db, "The fleet now")["items"] == [
        {"label": "Up to date", "value": "1", "note": "of 1 device", "tone": "ok"},
        {"label": "Behind", "value": "0", "note": "of 1 device"},
        {"label": "Skipped", "value": "0", "note": "of 1 device"},
        {"label": "Unknown", "value": "0", "note": "of 1 device"},
    ]
    one = section(db, "Devices behind")
    assert one["rows"] == [] and one["empty"] == "No device is behind."


def test_no_device_behind_is_not_said_of_one_whose_check_failed(env):  # noqa: F811
    _, db, _ = env
    store.add(db, product(name="Switch S24", url="https://vendor.example/s", **PATTERN))
    # a newer version was read before the vendor stopped answering: Check failed, not Behind
    db.run("UPDATE products SET installed = '7.1.0', latest = '7.2.0', error = 'HTTP 503'")
    one = section(db, "Devices behind")
    assert one["rows"] == []
    assert one["empty"] == "No device is known to be behind: 1 of 1 could not be compared."
    # and a product whose installed versions were never read has no device to be behind
    more = {"query": "bmc_info"} | QUERY
    store.add(db, product(name="Board X BMC", url="https://vendor.example/b", **PATTERN, **more))
    store.add(db, product(name="Label printer", reader="none"))  # checked by hand, if at all
    assert section(db, "Devices behind")["empty"] == (
        "No device is known to be behind: 1 of 1 could not be compared and 2 products have no"
        " installed version."
    )


def test_devices_behind_are_counted_for_each_product_the_most_first(env):  # noqa: F811
    one = section(seeded(env)[1], "Devices behind")
    assert [(r["label"], r["value"], r["text"], r["share"]) for r in one["rows"]] == [
        ("Board X BMC", 2, "2 of 4 · 10 days", 1.0),  # the skipped device is not behind
        ("Drive D7 SSD", 1, "1 of 2 · 3 days", 0.5),
    ]


def test_a_ranked_section_stops_at_ten_products_and_says_so(env):  # noqa: F811
    _, db, _ = env
    for n in range(12):
        store.add(db, product(name=f"Drive {n:02}", url="https://vendor.example/d", **PATTERN))
    db.run("UPDATE products SET installed = '1.0', latest = '1.1'")
    one = section(db, "Devices behind")
    assert [r["label"] for r in one["rows"]] == [f"Drive {n:02}" for n in range(10)]
    assert one["rows"][0]["text"] == "1 of 1"  # no day it was first read: no days
    assert one["note"].endswith("is not recorded. The first 10 of 12 products are shown.")


def test_the_days_since_a_latest_version_changed_are_counted_in_bands(env):  # noqa: F811
    one = section(seeded(env)[1], "Days since each product's latest version changed")
    assert [(r["label"], r["value"]) for r in one["rows"]] == [
        ("Under 7 days", 1),
        ("7 to 14 days", 1),
        ("14 to 21 days", 1),
        ("21 to 30 days", 1),
        ("30 to 90 days", 0),
        ("90 days or more", 1),
    ]
    assert one["note"].startswith("Covers 5 of 7 products: the ones with a latest version read.")
    # a stamp that is not one of the app's is no day, and one ahead of the clock is today
    assert reports.days("last spring", NOW) is None
    assert reports.days("2026-03-19 09:00:00", NOW) == 0


def test_failed_reads_are_of_products_alone_in_the_last_thirty_days(env):  # noqa: F811
    one = section(seeded(env)[1], "Vendor reads that failed")
    assert [(r["label"], r["value"], r["text"]) for r in one["rows"]] == [
        ("Camera hub", 2, "2 of 3"),  # its failed check of 10 February is too old
        ("Router R5", 1, "1 of 3"),
    ]
    assert "2 of 4 products checked were read every time." in one["note"]
    assert one["note"].endswith("so a renamed product is counted from its new name on.")


def test_a_check_s_other_reads_are_no_vendor_read_whatever_a_product_is_called(env):  # noqa: F811
    _, db, _ = env
    for name in ("Files", "Switch S24"):
        store.add(db, product(name=name, url="https://vendor.example/s", **PATTERN))
    run_id = db.run("INSERT INTO runs (started, status) VALUES ('2026-03-17 06:00:00', 'partial')")
    for name in ("Files", "Switch S24"):  # the first is the check's fetch of the files
        db.run(
            "INSERT INTO run_sources (run_id, name, error) VALUES (?, ?, 'HTTP 503')", run_id, name
        )
    one = section(db, "Vendor reads that failed")
    assert [(r["label"], r["text"]) for r in one["rows"]] == [("Switch S24", "1 of 1")]


def test_a_month_of_good_reads_says_so(env):  # noqa: F811
    _, db, _ = env
    assert section(db, "Vendor reads that failed")["empty"] == (
        "No vendor was checked in the last 30 days."
    )
    store.add(db, product(name="Switch S24", url="https://vendor.example/s", **PATTERN))
    check(db, "2026-03-17 06:00:00", {"Switch S24": True})
    one = section(db, "Vendor reads that failed")
    assert one["rows"] == []
    assert one["empty"] == (
        "Every check in the last 30 days read its vendor. Checks are kept by product name, so a"
        " renamed product is counted from its new name on."
    )


def test_a_version_is_counted_in_the_week_its_first_file_was_kept(env):  # noqa: F811
    one = section(seeded(env)[1], "Versions kept each week")
    (panel,) = one["panels"]
    assert [(p["at"], p["value"]) for p in panel["points"]] == [
        ("2026-03-02", 1.0),  # two files of one version
        ("2026-03-09", 3.0),  # a removed product's file is still a version kept
    ]
    assert panel["sentence"] == "3 versions in the last whole week, against 1 in the week before."
    assert one["note"].endswith("Covers only the 4 products with a kept file.")


def test_storage_is_summed_for_each_product_the_largest_first(env):  # noqa: F811
    one = section(seeded(env)[1], "Storage for each product")
    assert [(r["label"], r["value"], r["text"]) for r in one["rows"]] == [
        ("Board X BMC", 2048 * MB, "2.0 GB"),
        ("Router R5", 5 * MB, "5.0 MB"),
        ("Old camera (removed)", 3 * MB, "3.0 MB"),
        ("Drive D7 SSD", 1 * MB, "1.0 MB"),
    ]
    assert one["note"] == "7 files of 6 versions, 2.0 GB in all."


def test_a_renamed_product_s_files_are_one_product_s(env):  # noqa: F811
    _, db = seeded(env)
    db.run("UPDATE products SET name = 'Router R5 Pro' WHERE name = 'Router R5'")
    db.run(
        "INSERT INTO files (product_id, product, version, name, size, sha256, origin, saved)"
        " VALUES (?, 'Router R5 Pro', '5.6.1', 'notes.pdf', ?, '', 'upload', ?)",
        *(pid(db, "Router R5 Pro"), MB, "2026-03-17 08:00:00"),
    )
    one = section(db, "Storage for each product")
    assert (one["rows"][1]["label"], one["rows"][1]["text"]) == ("Router R5 Pro", "6.0 MB")
    assert one["note"] == "8 files of 6 versions, 2.0 GB in all."  # no version counted twice


def test_a_product_added_by_a_removed_one_s_name_is_not_given_its_files(env):  # noqa: F811
    _, db = seeded(env)
    store.add(db, product(name="Old camera", url="https://vendor.example/c", **PATTERN))
    db.run(
        "INSERT INTO files (product_id, product, version, name, size, sha256, origin, saved)"
        " VALUES (?, 'Old camera', '1.0', 'new.bin', ?, '', 'upload', ?)",
        *(pid(db, "Old camera"), 2 * MB, "2026-03-13 08:00:00"),
    )
    rows = section(db, "Storage for each product")["rows"]
    assert [(r["label"], r["text"]) for r in rows[2:4]] == [
        ("Old camera (removed)", "3.0 MB"),
        ("Old camera", "2.0 MB"),
    ]
    (panel,) = section(db, "Versions kept each week")["panels"]
    assert panel["points"][-1]["value"] == 4.0  # the same version number, of two products


def test_an_empty_database_says_so_in_every_section(env):  # noqa: F811
    s, db, _ = env
    sections = reports.build(db, now=NOW)
    assert [drawn(one) for one in sections] == [[]] * 6
    page = TestClient(create_app(s, db), base_url=BASE).get("/reports")
    assert page.status_code == 200
    for one in sections:
        assert one["empty"] != "Nothing to show yet." and one["empty"] in page.text


def test_the_page_has_its_tab_and_the_phone_is_sent_the_same_sections(
    env, monkeypatch  # noqa: F811
):
    s, db = seeded(env)
    monkeypatch.setattr(reports, "build", functools.partial(reports.build, now=NOW))
    client = TestClient(create_app(s, db), base_url=BASE)
    calls, read = [], status.products
    monkeypatch.setattr(status, "products", lambda d: calls.append(d) or read(d))
    page = client.get("/reports")
    assert page.status_code == 200
    assert calls == [db]  # one reading of the fleet for the tiles and the tabs' counts
    assert page.text.index('href="/files"') < page.text.index('href="/reports"')
    assert page.text.index('href="/reports"') < page.text.index('href="/runs"')
    marked = page.text[page.text.index('aria-current="page"') - 80 :][:200]
    assert "/reports" in marked
    assert "2 of 4 · 10 days" in page.text and "2.0 GB" in page.text
    sent = client.get("/api/v1/reports").json()
    assert dt.datetime.fromisoformat(sent["generated"])
    assert sent["sections"] == reports.build(db, now=NOW, tz=s.common.timezone)
    sent["generated"] = "2026-03-18T12:00:00Z"
    path = FIXTURES / "reports.json"
    if os.environ.get("FIXTURES") == "write":
        path.write_text(json.dumps(sent, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    # compared as what it says, not as text: Prettier keeps a short list on one line
    assert json.loads(path.read_text(encoding="utf-8")) == sent

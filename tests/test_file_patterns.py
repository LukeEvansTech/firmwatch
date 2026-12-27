"""One timed search for the file of a release."""

import json
import subprocess

from firmwatch import db as store
from firmwatch import files, sources, sweep
from test_app import BASE, env, product, vendor  # noqa: F401  # pylint: disable=unused-import


def test_one_search_tries_links_before_file_names(monkeypatch):
    page = (
        "<dt>File Name:</dt><dd>board_1.2.zip</dd>"
        "<button onclick=\"downloadFirmware('firmware', '23')\">Get</button>"
        '<a href="board_1x2.zip">other</a><a href="BOARD_1.2.zip">first</a>'
        '<a href="board_1.2.zip">second</a>'
    )
    monkeypatch.setattr(sources, "fetch", lambda _url: page)
    searches = []
    run = subprocess.run

    def record(*args, check=False, **kwargs):
        searches.append((json.loads(kwargs["input"])[1], kwargs["timeout"]))
        return run(*args, check=check, **kwargs)

    monkeypatch.setattr(subprocess, "run", record)
    row = {"file": "board_{version}", "url": BASE, "reader": "supermicro"}
    hrefs = ["board_1x2.zip", "BOARD_1.2.zip", "board_1.2.zip"]
    assert files.link(row, "1.2") == f"{BASE}/{hrefs[1]}"
    data = [BASE, hrefs, ["board_1.2.zip"], files.LONGEST]
    assert searches == [(data, sources.SEARCH_SECONDS)]


def test_a_late_search_leaves_the_next_file_to_be_saved(env, vendor, monkeypatch):  # noqa: F811
    s, db, state = env
    served, asked = vendor
    monkeypatch.setattr(sources, "fetch", lambda _url: '<a href="fw.zip">Get</a>')

    def late(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", late)
    for name, rule in (("Board", "fw"), ("Router", BASE + "/{version}.zip")):
        store.add(db, product(name=name, reader="mikrotik", url=BASE, file=rule))
        state["latest"][name] = "1.2"
    served[BASE + "/1.2.zip"] = (b"firmware",)
    sweep.run(db, s)
    first, second = db.all("SELECT file_error FROM products ORDER BY name")
    assert first["file_error"] == f"the file pattern took over {sources.SEARCH_SECONDS} seconds"
    assert second["file_error"] is None
    assert asked == [BASE + "/1.2.zip"]
    assert [row["product"] for row in db.all("SELECT product FROM files")] == ["Router"]
    assert not list(files.root(s.common.db_path.parent).rglob("*.part"))


def test_a_file_pattern_timeout_allows_other_downloads(env, vendor, monkeypatch):  # noqa: F811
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

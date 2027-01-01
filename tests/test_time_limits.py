"""How long a vendor's file and a vendor's page may take, with the network and the clock stubbed.
The product here is invented."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import urllib.error
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import files, sources, sweep
from firmwatch.web import create_app
from test_app import BASE, FakeFile, env, product  # noqa: F401  # pylint: disable=unused-import

LATE = "the file took over an hour"


class SlowFile(FakeFile):
    """A file whose first piece comes and whose second read fails ``after`` seconds later."""

    def __init__(self, url, clock, after):
        super().__init__(url, b"first piece")
        self.clock, self.after = clock, after

    def read(self, n):
        if chunk := super().read(n):
            return chunk
        self.clock["now"] += self.after
        raise TimeoutError("deadline")


@pytest.fixture
def slow(monkeypatch):
    """A vendor whose file fails after ``state["after"]`` seconds, or comes whole when that is
    None; ``state["asked"]`` is the limits each download was given."""
    clock = {"now": 1000.0}
    state = {"after": files.FETCH_SECONDS, "asked": [], "connects": True, "clock": clock}

    def open_public(url, referer="", timeout=30, *, deadline=None):
        assert referer
        state["asked"].append((timeout, deadline))
        if state["after"] is None:
            return FakeFile(url, b"whole")
        if not state["connects"]:
            clock["now"] += state["after"]
            raise TimeoutError("deadline")
        return SlowFile(url, clock, state["after"])

    monkeypatch.setattr(files, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr(files.net, "open_public", open_public)
    return state


def router(db, state):
    state["latest"]["Router"] = "7.1"
    feed, file = "https://vendor.example/feed", "https://dl.vendor.example/{version}.npk"
    return store.add(db, product(name="Router", reader="mikrotik", url=feed, file=file))


def error(db, pid):
    return db.one("SELECT file_error FROM products WHERE id = ?", pid)["file_error"]


def on_disk(s):
    return [f for f in files.root(s.common.db_path.parent).rglob("*") if f.is_file()]


@pytest.mark.parametrize("connects", [True, False])
def test_a_file_out_of_time_is_left_for_the_next_check(env, slow, connects):  # noqa: F811
    s, db, state = env
    slow["connects"] = connects
    pid = router(db, state)
    sweep.run(db, s)
    assert slow["asked"] == [(60, 3600)]
    assert error(db, pid) == LATE
    assert not on_disk(s) and not db.all("SELECT * FROM files")
    page = TestClient(create_app(s, db), base_url=BASE).get("/issues")
    assert "File not fetched" in page.text and LATE in page.text
    slow["after"] = None
    sweep.run(db, s)
    assert error(db, pid) is None
    [kept] = db.all("SELECT * FROM files")
    assert (kept["version"], kept["size"]) == ("7.1", 5) and len(on_disk(s)) == 1


def test_a_silent_vendor_is_not_said_to_have_taken_an_hour(env, slow):  # noqa: F811
    s, db, state = env
    slow["after"] = 60
    pid = router(db, state)
    sweep.run(db, s)
    assert error(db, pid) == "TimeoutError"
    assert not on_disk(s)


def test_an_upload_has_no_time_limit(env, slow):  # noqa: F811
    s, db, state = env
    pid = router(db, state)
    row = db.one("SELECT * FROM products WHERE id = ?", pid)

    def chunks():
        yield b"one"
        slow["clock"]["now"] += files.FETCH_SECONDS * 2
        yield b"two"

    files.save(db, s.common.db_path.parent, row, "7.1", "fw.npk", "upload", chunks())
    assert db.one("SELECT size FROM files")["size"] == 6


def test_every_request_for_a_page_has_the_limit(monkeypatch):
    asked = []

    def get(url, **given):
        given.pop("user_agent")  # the second has its own: test_agent.py
        asked.append(given)
        if len(asked) == 1:
            raise urllib.error.HTTPError(url, 403, "refused", None, None)
        return b"page"

    monkeypatch.setattr(sources.net, "get_public", get)
    assert sources.fetch("https://vendor.example/a") == "page"
    assert asked == [{"limit": sources.LIMIT, "deadline": 120}] * 2

"""A vendor's file is kept only when all of it came. The server here is a real one on this
machine, so the end of an answer is what the network library makes of it; the product is
invented."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import socket
import threading

import pytest
from firmwatch import db as store
from firmwatch import files, sweep
from test_app import env, product  # noqa: F401  # pylint: disable=unused-import

OK = b"HTTP/1.1 200 OK\r\n"
CHUNKED = OK + b"Transfer-Encoding: chunked\r\n"


@pytest.fixture
def vendor(monkeypatch):
    """Gives the address of a file whose server sends these bytes and hangs up."""
    monkeypatch.setattr(files.net, "public_addresses", lambda host, port: ["127.0.0.1"])
    servers, threads = [], []

    def serve(*answers):
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(10)
        servers.append(server)

        def run():
            for answer in answers:
                peer, _ = server.accept()
                with peer:
                    peer.settimeout(10)
                    asked = b""
                    while b"\r\n\r\n" not in asked:
                        asked += peer.recv(4096)
                    peer.sendall(answer)

        threads.append(threading.Thread(target=run, daemon=True))
        threads[-1].start()
        return f"http://dl.vendor.example:{server.getsockname()[1]}/fw-{{version}}.npk"

    yield serve
    for thread in threads:
        thread.join(10)
    for server in servers:
        server.close()


def router(db, state, file):
    state["latest"]["Router"] = "7.1"
    feed = "https://vendor.example/feed"
    return store.add(db, product(name="Router", reader="mikrotik", url=feed, file=file))


def error(db, pid):
    return db.one("SELECT file_error FROM products WHERE id = ?", pid)["file_error"]


def on_disk(s):
    return [f for f in files.root(s.common.db_path.parent).rglob("*") if f.is_file()]


@pytest.mark.parametrize(
    "answer",
    [
        OK + b"Content-Length: 100\r\n\r\nfirst part",
        CHUNKED + b"\r\n5\r\nfirst\r\n",  # no last chunk
        CHUNKED + b"\r\n64\r\nfirst part",  # ends inside a chunk
    ],
)
def test_a_file_cut_short_leaves_nothing_and_is_asked_for_again(env, vendor, answer):  # noqa: F811
    s, db, state = env
    pid = router(db, state, vendor(answer, OK + b"Content-Length: 5\r\n\r\nwhole"))
    sweep.run(db, s)
    assert error(db, pid) == files.CUT_SHORT
    assert not on_disk(s) and not db.all("SELECT * FROM files")
    sweep.run(db, s)
    assert error(db, pid) is None
    [kept] = db.all("SELECT * FROM files")
    [file] = on_disk(s)
    assert (kept["version"], kept["size"], file.read_bytes()) == ("7.1", 5, b"whole")


@pytest.mark.parametrize(
    "head, body",
    [
        (OK, b"whole"),  # no length: the end of the answer is all there is to go by
        (OK + b"Content-Length: five\r\n", b"whole"),
        (CHUNKED, b"5\r\nwhole\r\n0\r\n\r\n"),
        (CHUNKED + b"Content-Length: 100\r\n", b"5\r\nwhole\r\n0\r\n\r\n"),  # not the file's
    ],
)
def test_a_file_with_no_usable_length_is_kept(env, vendor, head, body):  # noqa: F811
    s, db, state = env
    pid = router(db, state, vendor(head + b"\r\n" + body))
    sweep.run(db, s)
    assert error(db, pid) is None
    assert [f.read_bytes() for f in on_disk(s)] == [b"whole"]

"""A saved file keeps its own identity, even when SQLite reuses its row number."""

import re
import sqlite3
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import files
from firmwatch.web import create_app
from test_app import BASE, bmc, env  # noqa: F401  # pylint: disable=unused-import


def delete_form(client, file_id):
    action = f"/files/{file_id}/delete"
    form = client.get("/files").text.split(f'action="{action}"', 1)[1].split("</form>", 1)[0]
    return dict(re.findall(r'type="hidden" name="(instance)" value="([^"]+)"', form))


def test_old_delete_form_cannot_remove_an_identical_reupload(env):  # noqa: F811
    s, db, _ = env
    bmc(db)
    p = db.one("SELECT * FROM products")
    data = s.common.db_path.parent
    client = TestClient(create_app(s, db), base_url=BASE)

    def save():
        return files.save(db, data, p, "1.0", "fw.bin", "upload", [b"same"])

    file_id = save()
    action = f"/files/{file_id}/delete"
    old = delete_form(client, file_id)
    assert client.post(action, data=old, follow_redirects=False).status_code == 303
    assert save() == file_id
    current = db.one("SELECT * FROM files")
    for form in (old, {}):  # An open tab from before the upgrade has no instance.
        stale = client.post(action, data=form, follow_redirects=False)
        assert stale.status_code == 409 and "Reload Files" in stale.text
        assert db.one("SELECT * FROM files") == current
        assert files.path(data, current).read_bytes() == b"same"
    fresh = delete_form(client, file_id)
    assert fresh != old
    assert client.post(action, data=fresh, follow_redirects=False).status_code == 303
    assert not files.path(data, current).exists()


def test_old_numbered_directory_still_downloads_and_deletes_after_restart(env):  # noqa: F811
    s, _, _ = env
    data = s.common.db_path.parent
    path = files.root(data) / "7" / "old.bin"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old")
    with sqlite3.connect(data / "legacy.db") as c:
        c.executescript(store.SCHEMA)
        c.execute(
            "INSERT INTO files (id, product, version, name, size, sha256, origin, saved)"
            " VALUES (7, 'Board', '1.0', 'old.bin', 3, 'abc', 'upload', '2026-01-01T00:00:00Z')"
        )
    c.close()
    client = TestClient(create_app(s, store.open_db(data / "legacy.db")), base_url=BASE)
    assert client.get("/files/7/old.bin").content == b"old"
    form = delete_form(client, 7)
    reopened = TestClient(create_app(s, store.open_db(data / "legacy.db")), base_url=BASE)
    assert reopened.post("/files/7/delete", data=form, follow_redirects=False).status_code == 303
    assert not path.exists()


def test_new_upload_never_overwrites_an_unrecorded_numbered_file(env):  # noqa: F811
    s, db, _ = env
    bmc(db)
    data = s.common.db_path.parent
    orphan = files.root(data) / "1" / "fw.bin"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"old")
    p = db.one("SELECT * FROM products")
    assert files.save(db, data, p, "1.0", "fw.bin", "upload", [b"new"]) == 1
    assert files.path(data, db.one("SELECT * FROM files")).read_bytes() == b"new"
    assert orphan.read_bytes() == b"old"


def test_failed_move_does_not_block_next_upload(env, monkeypatch):  # noqa: F811
    s, db, _ = env
    bmc(db)
    p = db.one("SELECT * FROM products")
    data = s.common.db_path.parent

    def fail_move(*_):
        raise OSError("move failed")

    with monkeypatch.context() as m:
        m.setattr(files.os, "replace", fail_move)
        with pytest.raises(OSError, match="move failed"):
            files.save(db, data, p, "1.0", "a.bin", "upload", [b"a"])
    assert not db.all("SELECT * FROM files")
    assert not list(files.root(data).iterdir())
    files.save(db, data, p, "2.0", "b.bin", "upload", [b"b"])
    assert files.path(data, db.one("SELECT * FROM files")).read_bytes() == b"b"


def test_rollback_after_move_preserves_the_orphan_and_allows_retry(env, monkeypatch):  # noqa: F811
    s, db, _ = env
    bmc(db)
    p = db.one("SELECT * FROM products")
    data = s.common.db_path.parent
    tx = db.tx

    @contextmanager
    def rollback():
        with tx() as c:
            yield c
            raise sqlite3.OperationalError("commit failed")

    with monkeypatch.context() as m:
        m.setattr(db, "tx", rollback)
        with pytest.raises(sqlite3.OperationalError, match="commit failed"):
            files.save(db, data, p, "1.0", "fw.bin", "upload", [b"a"])
    assert not db.all("SELECT * FROM files")
    [orphan] = files.root(data).glob("*/fw.bin")
    files.save(db, data, p, "2.0", "fw.bin", "upload", [b"b"])
    assert orphan.read_bytes() == b"a"
    assert files.path(data, db.one("SELECT * FROM files")).read_bytes() == b"b"

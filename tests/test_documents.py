"""The release-notes step reads archives and documents within fixed bounds, in a separate process.
Every file here is made by hand, every device and product is invented, and no model is asked."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import io
import json
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from firmwatch import config
from firmwatch import db as store
from firmwatch import documents, files, notes, sweep
from firmwatch.web import create_app
from test_app import BASE, env, product  # noqa: F401  # pylint: disable=unused-import

ENTRY = 46  # bytes of an entry in the list, before its name
END = 22  # bytes of the end record
NOTHING = "No vendor page mentions this version, and the file holds no documents."


def packed(members: dict[str, bytes], kind: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", kind) as z:
        for name, raw in members.items():
            z.writestr(name, raw)
    return out.getvalue()


def saved(folder: Path, raw: bytes, name: str = "fw.zip") -> Path:
    path = folder / name
    path.write_bytes(raw)
    return path


def names(path: Path) -> list[str]:
    return [label for label, _ in documents.read(path, "fw")[0]]


def list_at(raw: bytes) -> tuple[int, int]:
    """Size and offset of the entry list of an archive without a comment."""
    size, offset = struct.unpack_from("<2L", raw, len(raw) - END + 12)
    return size, offset


def as_zip64(raw: bytes, size: int | None = None) -> bytes:
    """The archive with a zip64 end record, which alone says how long the list is."""
    listed, offset = list_at(raw)
    size = listed if size is None else size
    count = struct.unpack_from("<H", raw, len(raw) - END + 10)[0]
    at = len(raw) - END
    record = struct.pack("<4sQ2H2L4Q", b"PK\6\6", 44, 45, 45, 0, 0, count, count, size, offset)
    locator = struct.pack("<4sLQL", b"PK\6\7", 0, at, 1)
    end = struct.pack("<4s4H2LH", b"PK\5\6", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    return raw[:at] + record + locator + end


def pdf(text: str) -> bytes:
    """A PDF of one page that says ``text``."""
    drawn = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode()
    parts = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(drawn), drawn),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    places: list[int] = []
    for number, part in enumerate(parts, 1):
        places.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, part)
    table = b"".join(b"%010d 00000 n \n" % place for place in places)
    return (
        out
        + b"xref\n0 6\n0000000000 65535 f \n"
        + table
        + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % len(out)
    )


def test_a_member_whose_size_and_content_disagree_is_not_read(tmp_path):
    raw = bytearray(packed({"a/readme.txt": b"First.", "b/readme.txt": b"x" * 5000}))
    # the declared size of the second member, in its own header and in the entry list
    declared = struct.pack("<L", 5000)
    assert raw.count(declared) == 2
    path = saved(tmp_path, raw.replace(declared, struct.pack("<L", 50)))
    found, error = documents.read(path, "fw")
    assert found == [("fw › a/readme.txt", "First.")]
    assert error == "BadZipFile"


def test_no_member_is_read_past_the_limit(tmp_path, monkeypatch):
    asked = []
    read = zipfile.ZipExtFile.read

    def bounded(self, n=-1):
        asked.append(n)
        return read(self, n)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", bounded)
    monkeypatch.setattr(documents, "MEMBER_LIMIT", 100)
    path = saved(tmp_path, packed({"readme1.txt": b"x" * 101, "readme2.txt": b"x" * 100}))
    assert names(path) == ["fw › readme2.txt"]
    assert asked == [101]


@pytest.mark.parametrize(
    ("kind", "read"),
    [
        (zipfile.ZIP_STORED, True),
        (zipfile.ZIP_DEFLATED, True),
        (zipfile.ZIP_BZIP2, False),
        (zipfile.ZIP_LZMA, False),
    ],
)
def test_only_stored_and_deflated_members_are_read(tmp_path, kind, read):
    path = saved(tmp_path, packed({"readme.txt": b"1.0 fixes the fan"}, kind))
    assert documents.read(path, "fw") == (
        [("fw › readme.txt", "1.0 fixes the fan")] if read else [],
        None,
    )


def test_a_file_gives_a_fixed_number_of_documents_and_of_characters(tmp_path):
    many = {f"{n}/readme.txt": b"Fan." for n in range(documents.DOC_LIMIT + 5)}
    assert len(names(saved(tmp_path, packed(many)))) == documents.DOC_LIMIT
    long = {f"{n}/readme.txt": b"x" * 20_000 for n in range(5)}
    found, error = documents.read(saved(tmp_path, packed(long)), "fw")
    assert error is None
    assert [len(text) for _, text in found] == [12_000, 12_000, 6_000]
    assert sum(len(text) for _, text in found) == documents.TOTAL_LIMIT


def test_a_full_version_starts_no_more_readers(env, monkeypatch):  # noqa: F811
    s, db, _ = env
    pid = store.add(db, product(name="Board", reader="none"))
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    data = s.common.db_path.parent
    for n in range(4):
        files.save(db, data, p, "1.0", f"{n}.txt", "upload", [b"text"])
    opened = []

    def read(_path, label):
        opened.append(label)
        return json.dumps({"texts": [[label, "x" * documents.TEXT_LIMIT]], "error": None}).encode()

    monkeypatch.setattr(notes, "_read_apart", read)
    found = notes.gather(db, data, p, "1.0")
    assert sum(len(text) for _, text in found) == documents.TOTAL_LIMIT
    assert len(opened) == 3


def test_empty_documents_count_towards_the_number_opened(tmp_path):
    blank = {f"{n}/readme.txt": b" " for n in range(documents.DOC_LIMIT)}
    assert not names(saved(tmp_path, packed(blank | {"readme.txt": b"Fan."})))


def test_a_long_member_name_is_cut_from_its_front(tmp_path):
    [label] = names(saved(tmp_path, packed({"d" * 500 + "/readme.txt": b"Fan."})))
    assert label.endswith("d/readme.txt") and len(label) == len("fw › ") + documents.NAME_LIMIT


def test_the_size_of_the_entry_list_is_read_from_the_end_record():
    raw = packed({"readme.txt": b"Fan.", "fw.bin": b"\0"})
    size = 2 * ENTRY + len("readme.txt") + len("fw.bin")
    commented = raw[:-2] + struct.pack("<H", 7) + b"comment"
    plain = (raw, commented, as_zip64(raw))
    for archive in (*plain, *(b"installer" + a for a in plain)):
        assert documents.list_size(io.BytesIO(archive)) == size
    for other in (b"", b"PK\5\6", b"\0" * 100, b"\0" * 80_000):
        assert documents.list_size(io.BytesIO(other)) == 0


def test_a_zip64_archive_is_read_like_another(tmp_path):
    path = saved(tmp_path, as_zip64(packed({"readme.txt": b"1.0 fixes the fan"})))
    assert documents.read(path, "fw") == ([("fw › readme.txt", "1.0 fixes the fan")], None)


@pytest.mark.parametrize("zip64", [False, True])
def test_an_archive_with_a_large_entry_list_is_not_opened(tmp_path, monkeypatch, zip64):
    raw = packed({"readme.txt": b"Fan."})
    size = documents.LIST_LIMIT + 1
    if zip64:
        raw = as_zip64(raw, size)
    else:
        raw = raw[: -END + 12] + struct.pack("<L", size) + raw[-END + 16 :]
    opened: list[Path] = []
    monkeypatch.setattr(documents.zipfile, "ZipFile", lambda f, *_a: opened.append(f))
    assert documents.read(saved(tmp_path, raw), "fw") == ([], "EntryListTooLarge")
    assert not opened


def test_a_document_kept_as_the_file_itself_is_read(tmp_path):
    path = saved(tmp_path, b" 1.0 fixes the fan\n", "notes.txt")
    assert documents.read(path, "notes.txt") == ([("notes.txt", "1.0 fixes the fan")], None)
    big = saved(tmp_path, b"x" * (documents.MEMBER_LIMIT + 1), "big.txt")
    assert documents.read(big, "big.txt") == ([], None)


def test_the_reader_caps_its_memory_before_it_reads(tmp_path, monkeypatch, capsys):
    done: list[object] = []
    none = documents.resource.RLIM_INFINITY
    monkeypatch.setattr(documents.sys, "platform", "linux")
    monkeypatch.setattr(documents.resource, "getrlimit", lambda _what: (none, none))
    monkeypatch.setattr(documents.resource, "setrlimit", lambda what, to: done.append((what, to)))

    def read(_path, _label):
        done.append("read")
        return [], None

    monkeypatch.setattr(documents, "read", read)
    assert documents.main([str(tmp_path), "fw"]) == 0
    limit = documents.MEMORY_LIMIT
    assert done == [(documents.resource.RLIMIT_AS, (limit, limit)), "read"]
    assert json.loads(capsys.readouterr().out) == {"texts": [], "error": None}
    # a lower limit that is already set stays
    monkeypatch.setattr(documents.resource, "getrlimit", lambda _what: (1000, 1000))
    documents.limit_memory()
    assert done[-1] == (documents.resource.RLIMIT_AS, (1000, 1000))
    monkeypatch.setattr(documents.resource, "getrlimit", lambda _what: (500, none))
    documents.limit_memory()
    assert done[-1] == (documents.resource.RLIMIT_AS, (500, 500))


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux enforces the limit")
def test_the_memory_limit_holds():
    code = (
        "from firmwatch import documents\n"
        "documents.limit_memory()\n"
        "bytearray(documents.MEMORY_LIMIT)\n"
    )
    root = Path(documents.__file__).parent.parent
    ended = subprocess.run(
        [sys.executable, "-c", code], cwd=root, capture_output=True, check=False, timeout=60
    )
    assert ended.returncode == 1 and b"MemoryError" in ended.stderr


def test_the_real_reader_reads_a_small_archive(tmp_path, caplog):
    members = {"pkg/Readme.txt": b"1.0 fixes the fan \xe2\x80\x94 at last", "pkg/fw.bin": b"\0"}
    path = saved(tmp_path, packed(members | {"pkg/notes.pdf": pdf("Adds event logs")}))
    found, failed = notes.archive_texts(path, "fw.zip")
    assert not failed
    assert found == [
        ("fw.zip › pkg/Readme.txt", "1.0 fixes the fan — at last"),
        ("fw.zip › pkg/notes.pdf", "Adds event logs"),
    ]
    assert not caplog.records


def test_the_real_reader_names_the_error_of_a_file_it_cannot_read(tmp_path, caplog):
    path = saved(tmp_path, b"not a PDF", "notes.pdf")
    assert notes.archive_texts(path, "notes.pdf") == ([], True)
    assert "notes: notes.pdf unreadable: " in caplog.text


def stand_in(monkeypatch, code: str) -> None:
    monkeypatch.setattr(notes, "READER", (sys.executable, "-c", code))


FAILURES = {
    "exit code": ("raise SystemExit(3)", "the reader ended with 3"),
    "killed": ("import os; os.kill(os.getpid(), 9)", "the reader ended with -9"),
    "too slow": ("import time; time.sleep(60)", "the reader ended with -9"),
    "silent but alive": (
        "import os, time; os.close(1); time.sleep(60)",
        "the reader ended with -9",
    ),
    "endless output": ("while True: print('x' * 1000)", "the reader wrote too much"),
    "no output": ("pass", "Expecting value"),
    "not JSON": ("print('hello')", "Expecting value"),
    "another shape": ('print(\'{"texts": 1, "error": null}\')', "not iterable"),
    "another kind": ("print('[]')", "list indices"),
    "missing key": ("print('{}')", "error"),
}


@pytest.mark.parametrize("failure", FAILURES)
def test_a_reader_that_fails_gives_no_documents(tmp_path, monkeypatch, caplog, failure):
    code, why = FAILURES[failure]
    stand_in(monkeypatch, code)
    monkeypatch.setattr(notes, "DEADLINE", 1 if why.endswith("-9") else 60)
    assert notes.archive_texts(tmp_path / "fw.zip", "fw.zip") == ([], True)
    [line] = caplog.messages
    assert line.startswith("notes: fw.zip gave no documents: ") and why in line


def test_the_reader_is_given_a_path_and_a_label_and_no_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRMWATCH_PROMETHEUS_URL", "http://prometheus.example.test:9090")
    stand_in(
        monkeypatch,
        "import json, os, sys\n"
        "seen = [['args', ' '.join(sys.argv[1:])], ['env', ' '.join(os.environ)]]\n"
        "print(json.dumps({'texts': seen, 'error': None}))",
    )
    (args, given), failed = notes.archive_texts(tmp_path / "fw.zip", "fw.zip")
    assert not failed
    assert args == ("args", f"{tmp_path / 'fw.zip'} fw.zip")
    assert "FIRMWATCH" not in given[1]


def test_a_file_whose_reader_fails_is_not_opened_again(env, monkeypatch):  # noqa: F811
    _, db, state = env
    monkeypatch.setenv("FIRMWATCH_LLM_URL", "http://llm.example.test/v1")
    s = config.load()
    monkeypatch.setattr(notes.sources, "fetch", lambda _url: "")
    pid = store.add(db, product(name="Router", reader="mikrotik", url="https://router.example/f"))
    state["latest"]["Router"] = "1.0"
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    files.save(db, s.common.db_path.parent, p, "1.0", "fw.zip", "upload", [b"\0"])
    stand_in(monkeypatch, "raise SystemExit(1)")
    opened, asked = [], []
    real = notes.archive_texts

    def archive_texts(path, label, *args):
        opened.append(label)
        return real(path, label, *args)

    monkeypatch.setattr(notes, "archive_texts", archive_texts)
    monkeypatch.setattr(notes.llm_cache, "ask", lambda *_a, **_k: asked.append(1))
    sweep.run(db, s)
    sweep.run(db, s)
    assert opened == ["fw.zip"] and not asked
    row = db.one("SELECT changes, texts FROM notes WHERE product_id = ?", pid)
    assert (row["changes"], row["texts"]) == ("[]", "[]")
    assert notes.for_page(db)[pid, "1.0"]["why_none"] == NOTHING
    assert NOTHING in TestClient(create_app(s, db), base_url=BASE).get("/files").text


def test_a_reader_that_cannot_be_started_is_tried_at_the_next_check(tmp_path, monkeypatch):
    monkeypatch.setattr(notes, "READER", (str(tmp_path / "missing"),))
    with pytest.raises(OSError):
        notes.archive_texts(tmp_path / "fw.zip", "fw.zip")


@pytest.mark.parametrize("partial", [False, True])
def test_a_model_retry_keeps_the_result_of_a_failed_file_read(
    env, monkeypatch, partial  # noqa: F811
):
    _, db, state = env
    monkeypatch.setenv("FIRMWATCH_LLM_URL", BASE)
    s = config.load()
    data = s.common.db_path.parent
    pid = store.add(db, product(name="Router", reader="mikrotik", url=BASE))
    state["latest"]["Router"] = "1.0"
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    file_id = files.save(db, data, p, "1.0", "fw.zip", "upload", [b"first"])
    instance = db.one("SELECT instance FROM files WHERE id = ?", file_id)["instance"]
    monkeypatch.setattr(notes.sources, "fetch", lambda _url: "Version 1.0 fixes the fan")
    opened, asked = [], []

    def read(_path, label):
        opened.append(label)
        if partial:
            return json.dumps({"texts": [[label, "First document"]], "error": "EOFError"}).encode()
        raise ValueError("reader stopped")

    def ask(_db, _model, prompt, **_kwargs):
        asked.append(prompt)

    monkeypatch.setattr(notes, "_read_apart", read)
    monkeypatch.setattr(notes.llm_cache, "ask", ask)
    sweep.run(db, s)
    db = store.open_db(s.common.db_path)
    sweep.run(db, s)
    assert opened == ["fw.zip"] and len(asked) == 2
    assert asked[0] == asked[1] and "fixes the fan" in asked[1]
    assert ("First document" in asked[1]) == partial
    assert not notes.for_page(db)

    assert files.delete(db, data, file_id, instance) is not None
    files.save(db, data, p, "1.0", "fw.zip", "upload", [b"second"])
    monkeypatch.setattr(notes.llm_cache, "ask", lambda *_a, **_k: {"changes": []})
    sweep.run(db, s)
    assert opened == ["fw.zip", "fw.zip"]
    assert (pid, "1.0") in notes.for_page(db)


def test_each_upload_keeps_its_own_document_result(env, monkeypatch):  # noqa: F811
    s, db, _ = env
    data = s.common.db_path.parent
    pid = store.add(db, product(name="Router", reader="none"))
    p = db.one("SELECT * FROM products WHERE id = ?", pid)
    body = [b"Release information"]
    file_id = files.save(db, data, p, "1.0", "first.pdf", "upload", body)
    instance = db.one("SELECT instance FROM files WHERE id = ?", file_id)["instance"]

    def read(_path, label):
        if label == "first.pdf":
            assert files.delete(db, data, file_id, instance) is not None
            new = files.save(db, data, p, "1.0", "second.txt", "upload", body)
            assert new == file_id
            raise ValueError("reader stopped")
        return json.dumps({"texts": [[label, "Release information"]], "error": None}).encode()

    monkeypatch.setattr(notes, "_read_apart", read)
    assert not notes.gather(db, data, p, "1.0")
    assert notes.gather(db, data, p, "1.0") == [("second.txt", "Release information")]

"""One product's odd answer or slow download does not hold back the other products' alerts or
notes. Every device and product here is invented."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import json
import threading

import pytest
from fastapi.testclient import TestClient
from firmwatch import config
from firmwatch import db as store
from firmwatch import files, notes, sources, status, sweep, versions
from firmwatch.web import create_app
from test_app import BASE, env, product, vendor  # noqa: F401  # pylint: disable=unused-import

READ = sources.read  # the real one: ``env`` replaces it
HALF = "\ud800"  # half of a two-part character: JSON can carry it, UTF-8 cannot
ESCAPED = "\\ud800"
FEED = "https://nas.example/train/manifest.json"
TRAINS = "https://nas.example/trains_v2.json"
ROUTER = "https://router.example/feed"
FILE = "https://dl.router.example/{version}.npk"


def router(db, **given):
    """A product read by its RouterOS feed, with a typed version that is behind."""
    given = {"reader": "mikrotik", "url": ROUTER, "installed": "7.0"} | given
    return store.add(db, product(name="Router", **given))


def serve(monkeypatch, pages):
    """The real readers over ``pages``, by address."""
    monkeypatch.setattr(sources, "read", READ)
    monkeypatch.setattr(sources, "fetch", lambda url: pages[url])


def recorded(db, run_id):
    return db.one("SELECT * FROM runs WHERE id = ?", run_id)


def test_a_version_no_database_takes_fails_its_own_product_only(env, monkeypatch):  # noqa: F811
    s, db, state = env
    store.add(db, product(name="Appliance", reader="truenas", url=FEED, scheme="release"))
    router(db)
    pages = {FEED: '{"version": "25.10.1"}', ROUTER: "7.1 1795173070"}
    serve(monkeypatch, pages)
    sweep.run(db, s)
    assert state["pushed"] == []  # the baseline
    pages |= {FEED: json.dumps({"version": HALF}), ROUTER: "7.2 1795173070"}
    run_id = sweep.run(db, s)
    assert state["pushed"] == ["New firmware: Router"]
    assert recorded(db, run_id)["status"] == "partial"
    appliance = status.products(db)[0]
    assert appliance.row["latest"] == "25.10.1" and appliance.state == "failed"


def test_a_failure_that_quotes_the_feed_is_stored_and_shown(env, monkeypatch):  # noqa: F811
    s, db, state = env
    store.add(db, product(name="Appliance", reader="truenas-next", url=TRAINS, scheme="release"))
    router(db)
    train = HALF + "x" * 5000
    listed = {"trains": {train: {"description": "Train 27"}}}
    pages = {
        TRAINS: json.dumps(listed),
        f"https://nas.example/{train}/releases.json": "[]",
        ROUTER: "7.1 1795173070",
    }
    serve(monkeypatch, pages)
    sweep.run(db, s)
    pages[ROUTER] = "7.2 1795173070"
    run_id = sweep.run(db, s)
    assert state["pushed"] == ["New firmware: Router"]
    why = status.products(db)[0].row["error"]
    assert why.startswith(f"no release listed for {ESCAPED}x") and len(why) == sweep.REASON
    source = db.one("SELECT error FROM run_sources WHERE run_id = ? AND name = 'Appliance'", run_id)
    assert source["error"] == why
    page = TestClient(create_app(s, db), base_url=BASE).get("/issues")
    assert page.status_code == 200 and ESCAPED in page.text


def test_a_file_failure_that_quotes_the_address_is_stored(env, monkeypatch):  # noqa: F811
    s, db, state = env
    pid = router(db, file=FILE)
    state["latest"]["Router"] = "7.1"

    def refused(*_a):
        raise ValueError(f"netloc '{HALF}.example' is not valid")

    monkeypatch.setattr(sweep.files, "fetch", refused)
    run_id = sweep.run(db, s)
    assert recorded(db, run_id)["error"] is None
    why = db.one("SELECT file_error FROM products WHERE id = ?", pid)["file_error"]
    assert why == f"netloc '{ESCAPED}.example' is not valid"


def test_a_download_that_does_not_end_does_not_hold_the_alert(env, monkeypatch):  # noqa: F811
    s, db, state = env
    pid = router(db, file=FILE)
    monkeypatch.setattr(sweep.files, "fetch", lambda *_a: 1)
    state["latest"]["Router"] = "7.1"
    sweep.run(db, s)  # the baseline
    asked, end = threading.Event(), threading.Event()

    def slow(*_a):
        asked.set()
        end.wait(30)
        return 1

    monkeypatch.setattr(sweep.files, "fetch", slow)
    state["latest"]["Router"] = "7.2"
    check = threading.Thread(target=sweep.run, args=(db, s))
    check.start()
    try:
        assert asked.wait(10)
        assert state["pushed"] == ["New firmware: Router"]  # while the download still runs
        alerted = db.one("SELECT alerted FROM products WHERE id = ?", pid)["alerted"]
        assert alerted == "7.2"
        assert sweep.run(db, s) == 0  # the lock still covers the download
    finally:
        end.set()
        check.join(10)
    assert not check.is_alive()
    assert sweep.run(db, s) > 0
    assert state["pushed"] == ["New firmware: Router"]


def test_a_check_stopped_in_its_download_does_not_alert_again(env, monkeypatch):  # noqa: F811
    s, db, state = env
    router(db, file=FILE)
    monkeypatch.setattr(sweep.files, "fetch", lambda *_a: 1)
    state["latest"]["Router"] = "7.1"
    sweep.run(db, s)

    def stopped(*_a):
        raise SystemExit

    monkeypatch.setattr(sweep.files, "fetch", stopped)
    state["latest"]["Router"] = "7.2"
    with pytest.raises(SystemExit):
        sweep.run(db, s)
    monkeypatch.setattr(sweep.files, "fetch", lambda *_a: 1)
    sweep.run(db, s)
    assert state["pushed"] == ["New firmware: Router"]


def test_the_alert_says_what_is_kept_when_it_goes_out(env, vendor, monkeypatch):  # noqa: F811
    s, db, state = env
    served, _ = vendor
    router(db, file=FILE)
    for version in ("7.1", "7.2"):
        served[FILE.replace("{version}", version)] = (b"fw",)
    state["latest"]["Router"] = "7.1"
    sweep.run(db, s)
    said, answers = [], iter(["failed: ConnectionError", "sent"])

    def push(_urls, _title, body, *_a, **_k):
        said.append(body)
        return next(answers)

    monkeypatch.setattr(sweep.notify, "send", push)
    state["latest"]["Router"] = "7.2"
    sweep.run(db, s)  # refused by the channel, and the file is fetched after it
    sweep.run(db, s)
    assert said == [
        "7.2 · 1 behind, oldest 7.0 · no file kept yet",
        "7.2 · 1 behind, oldest 7.0 · file kept",
    ]


def test_the_alert_says_yet_only_where_the_check_fetches_a_file(env, monkeypatch):  # noqa: F811
    s, db, state = env
    router(db)  # no file address: the check never fetches a file for it
    state["latest"]["Router"] = "7.1"
    sweep.run(db, s)
    said = []

    def push(_urls, _title, body, *_a, **_k):
        said.append(body)
        return "sent"

    monkeypatch.setattr(sweep.notify, "send", push)
    state["latest"]["Router"] = "7.2"
    sweep.run(db, s)
    assert said == ["7.2 · 1 behind, oldest 7.0 · no file kept"]


def noted(env, monkeypatch, *names):  # noqa: F811
    """Products with one kept document each, and the model on."""
    _, db, state = env
    monkeypatch.setenv("FIRMWATCH_LLM_URL", "http://llm.example.test/v1")
    s = config.load()
    monkeypatch.setattr(notes.sources, "fetch", lambda _url: "")
    for name in names:
        pid = store.add(db, product(name=name, reader="mikrotik", url=ROUTER))
        state["latest"][name] = "1.0"
        p = db.one("SELECT * FROM products WHERE id = ?", pid)
        text = b"1.0 fixes the fan"
        files.save(db, s.common.db_path.parent, p, "1.0", "notes.txt", "upload", [text])
    return s, db


def test_a_long_saved_version_is_kept_without_reading_notes(env, monkeypatch):  # noqa: F811
    s, db = noted(env, monkeypatch, "Router")
    old = "1" * (versions.LONGEST + 1)
    db.run("UPDATE files SET version = ?", old)
    db.run("UPDATE products SET notes_url = ?", FILE)
    reads = []
    monkeypatch.setattr(sources, "fetch", lambda url: reads.append(url) or "")
    monkeypatch.setattr(notes, "_read_apart", lambda *a: pytest.fail("unexpected file read"))
    for _ in range(2):
        sweep.run(db, s)
    row = db.one("SELECT product_id, version FROM files")
    assert row["version"] == old and not reads
    assert "too long" in notes.for_page(db)[row["product_id"], old]["why_none"]


def test_notes_skip_a_kept_version_over_the_limit(env, monkeypatch, caplog):  # noqa: F811
    s, db = noted(env, monkeypatch, "Appliance", "Router")
    limit = "v" * versions.LONGEST
    db.run("UPDATE files SET version = ? WHERE product = 'Appliance'", limit + "1")
    db.run("UPDATE files SET version = ? WHERE product = 'Router'", limit)
    gathered = []

    def gather(_db, _data, _product, version):
        gathered.append(version)
        return []

    monkeypatch.setattr(notes, "gather", gather)
    run_id = sweep.run(db, s)
    assert gathered == [limit]
    source = db.one("SELECT * FROM run_sources WHERE run_id = ? AND name = ?", run_id, notes.SOURCE)
    assert source["count"] == 1
    assert (
        source["error"] == f"no notes for Appliance (version longer than {len(limit)} characters)"
    )
    assert limit + "1" not in caplog.text


def test_notes_that_fail_for_one_version_are_written_for_the_others(
    env, monkeypatch, caplog  # noqa: F811
):
    s, db = noted(env, monkeypatch, "Appliance", "Router")

    def ask(_db, _model, prompt, *_a, **_k):
        if "Appliance" in prompt:
            raise KeyError("a mistake in this app")
        return {"changes": [{"change": "Quieter fan.", "quote": "fixes the fan"}]}

    monkeypatch.setattr(notes.llm_cache, "ask", ask)
    run_id = sweep.run(db, s)
    router_id = db.one("SELECT id FROM products WHERE name = 'Router'")["id"]
    got = notes.for_page(db)
    assert list(got) == [(router_id, "1.0")]
    assert got[router_id, "1.0"]["changes"][0]["change"] == "Quieter fan."
    source = db.one("SELECT * FROM run_sources WHERE run_id = ? AND name = ?", run_id, notes.SOURCE)
    assert (source["count"], source["error"]) == (1, "no notes for Appliance 1.0")
    assert recorded(db, run_id)["status"] == "partial"
    # the log has the error in full, so a mistake in the app is found
    assert "notes: Appliance 1.0 failed" in caplog.text and "a mistake in this app" in caplog.text


def test_saved_notes_use_printable_text_on_the_page_and_phone(env, monkeypatch):  # noqa: F811
    s, db = noted(env, monkeypatch, "Router")
    pid = db.one("SELECT id FROM products")["id"]
    db.run(
        "INSERT INTO notes (product_id, version, changes, texts, made) VALUES (?, ?, ?, ?, ?)",
        pid,
        "1.0",
        json.dumps([{"change": f"Fan {HALF}", "quote": f"Quiet {HALF}"}]),
        json.dumps([{"label": f"Notes {HALF}", "text": f"Quiet {HALF}"}]),
        notes.runs.now(),
    )
    client = TestClient(create_app(s, db), base_url=BASE)
    page = client.get("/files")
    assert page.status_code == 200 and f"Fan {ESCAPED}" in page.text
    assert f"Quiet {ESCAPED}" in page.text and f"Notes {ESCAPED}" in page.text
    [version] = client.get(f"/api/v1/products/{pid}/files").json()["versions"]
    assert version["changes"] == [{"change": f"Fan {ESCAPED}", "quote": f"Quiet {ESCAPED}"}]
    assert notes.for_page(db)[pid, "1.0"]["texts"][0]["text"] == f"Quiet {ESCAPED}"


def test_half_a_character_in_a_document_or_an_answer_is_escaped(env, monkeypatch):  # noqa: F811
    s, db = noted(env, monkeypatch, "Router")
    read = {"texts": [["notes.txt", f"1.0 fixes the {HALF} fan"]], "error": None}
    monkeypatch.setattr(notes, "_read_apart", lambda _path, _label: json.dumps(read).encode())

    def ask(_db, _model, prompt, *_a, **_k):
        assert ESCAPED in prompt and prompt.encode()
        return {"changes": [{"change": f"Quieter {HALF} fan.", "quote": f"the {HALF} fan"}]}

    monkeypatch.setattr(notes.llm_cache, "ask", ask)
    sweep.run(db, s)
    got = notes.for_page(db)[db.one("SELECT id FROM products")["id"], "1.0"]
    assert got["changes"] == [
        {"change": f"Quieter {ESCAPED} fan.", "quote": f"the {ESCAPED} fan"},
    ]
    assert got["texts"][0]["text"] == f"1.0 fixes the {ESCAPED} fan"
    page = TestClient(create_app(s, db), base_url=BASE).get("/files")
    assert page.status_code == 200 and f"Quieter {ESCAPED} fan." in page.text


@pytest.mark.parametrize("partial", [False, True])
def test_a_stopped_reader_is_not_repeated_on_a_model_retry(env, monkeypatch, partial):  # noqa: F811
    s, db = noted(env, monkeypatch, "Router")
    monkeypatch.setattr(sources, "fetch", lambda _url: "1.0 fixes the fan")
    opened, asked = [], []

    def read(_path, label):
        opened.append(label)
        if not partial:
            raise ValueError("reader stopped")
        return json.dumps({"texts": [[label, "Earlier document"]], "error": "End"}).encode()

    def ask(_db, _model, prompt, **_kwargs):
        asked.append(prompt)
        return {"changes": []} if len(asked) == 3 else None

    monkeypatch.setattr(notes, "_read_apart", read)
    monkeypatch.setattr(notes.llm_cache, "ask", ask)
    for _ in range(3):
        sweep.run(db, s)
    assert opened == ["notes.txt"]
    assert len(asked) == 3 and len(set(asked)) == 1
    assert ("Earlier document" in asked[-1]) == partial
    assert db.one("SELECT 1 FROM notes")

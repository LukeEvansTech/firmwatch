"""How a vendor page is read: its words, its links, and the bounds on each. Every page, product
and link here is invented."""

from multiprocessing import get_context

import pytest
from fieldkit import runs
from firmwatch import files, sources, web
from firmwatch.web import create_app
from test_app import _NoThread, bmc, env  # noqa: F401  # pylint: disable=unused-import

URL = "https://vendor.example/fw/"


def test_the_words_of_a_page_leave_out_scripts_styles_and_comments():
    page = (
        "<title>Board &amp; BMC</title><style>p { color: red }</style>"
        "<SCRIPT>if (a < b) { version = '9.9' }</SCRIPT ><!-- <p>8.8</p> -->"
        "<p>Version<br>1.2&nbsp;<b>new</b></p> 3 < 4"
    )
    assert sources.page_text(page) == "Board & BMC Version 1.2 new 3 < 4"


def test_the_words_and_links_of_a_feed_include_its_cdata_sections(monkeypatch):
    feed = (
        "<item><description><![CDATA[<p>Release 1.4</p>"
        '<a href="fw_1.4.zip">File</a>]]></description></item>'
    )
    monkeypatch.setattr(sources, "fetch", lambda _url: feed)
    product = {"file": "fw_{version}", "url": URL, "reader": "pattern"}
    assert files.link(product, "1.4") == URL + "fw_1.4.zip"
    assert sources.pattern(feed, r"Release ([\d.]+)", "dotted") == "1.4"


def test_only_the_first_part_of_a_long_document_is_read(monkeypatch):
    monkeypatch.setattr(sources, "LIMIT", 20)
    assert sources.page_text("<p>first</p>" + " " * 20 + "<p>second</p>") == "first"


@pytest.mark.parametrize("part", ["<script>", "<", "<a ", "<!--", "File Name:</dt><dd", "BIOS_"])
def test_a_page_of_one_repeated_part_is_read_in_seconds(part):
    child = get_context("spawn").Process(target=_read_page, args=(part,))
    child.start()
    child.join(20)
    if child.is_alive():
        child.kill()
        child.join()
        pytest.fail("reading the page took over 20 seconds")
    assert child.exitcode == 0


def _read_page(part):
    page = part * (300_000 // len(part))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sources, "fetch", lambda _url: page)
        _check_readers(page)


def _check_readers(page):
    assert isinstance(sources.page_text(page), str)
    with pytest.raises(ValueError, match="no BIOS file name"):
        sources.supermicro(page, "bios")
    with pytest.raises(ValueError, match="no link"):
        files.link({"file": "fw_{version}", "url": URL, "reader": "supermicro"}, "1.2")


def test_a_pattern_that_takes_too_long_is_a_failed_read(monkeypatch):
    monkeypatch.setattr(sources, "SEARCH_SECONDS", 1)
    with pytest.raises(ValueError, match="pattern took over 1 seconds"):
        sources.pattern("1" * 60, r"(?:\d+)+x", "dotted")


def test_a_file_pattern_is_not_tried_on_a_very_long_link(monkeypatch):
    long = "x" * files.LONGEST
    page = (
        f'<a href="/{long}/fw_1.2.zip">long</a><a href="/fw_1.2.zip?a=1&amp;b=2">short</a>'
        f"<dt>File Name:</dt><dd>{long}_board_1.2.zip</dd>"
        "<button onclick=\"downloadFirmware('firmware', '100');\">Download</button>"
        "<dt>File Name:</dt><dd>board_1.2.zip</dd>"
        "<button onclick=\"downloadFirmware('firmware', '200');\">Download</button>"
    )
    monkeypatch.setattr(sources, "fetch", lambda _url: page)
    product = {"file": "fw_{version}", "url": URL, "reader": "supermicro"}
    assert files.link(product, "1.2") == "https://vendor.example/fw_1.2.zip?a=1&b=2"
    found = files.link(product | {"file": "board_{version}"}, "1.2")
    assert found == "https://vendor.example/support/resources/getfile.php?SoftwareItemID=200"


def test_a_button_belongs_to_the_file_name_before_it(monkeypatch):
    page = (
        "<dt>File Name:</dt><dd>board_1.2.zip</dd><dt>File Name:</dt><dd>notes.pdf</dd>"
        "<button onclick=\"downloadFirmware('firmware', '100');\">Download</button>"
    )
    monkeypatch.setattr(sources, "fetch", lambda _url: page)
    with pytest.raises(ValueError, match="no link"):
        files.link({"file": "board_{version}", "url": URL, "reader": "supermicro"}, "1.2")


def test_a_missed_check_is_caught_up_once(env, monkeypatch):  # noqa: F811
    s, db, _ = env
    started = []
    monkeypatch.setattr(web.scheduler, "start", lambda *a, **k: None)
    monkeypatch.setattr(web.threading, "Thread", lambda **k: started.append(k) or _NoThread())
    bmc(db)

    def catches_up(trigger, status, stamp):
        started.clear()
        insert = "INSERT INTO runs (started, trigger, status) VALUES (?, ?, ?)"
        db.run(insert, stamp, trigger, status)
        create_app(s, db, start_scheduler=True)
        return bool(started)

    assert catches_up("schedule", "interrupted", runs.now())
    for status in ("running", "interrupted"):
        assert not catches_up("start", status, runs.now())
    # a scheduled time has passed since that catch-up began
    assert catches_up("start", "interrupted", "2020-01-01 00:00:00")

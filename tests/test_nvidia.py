"""NVIDIA's downloader: the newest release for one card, and its file checked by SHA-256. The
answers are the API's own shape with an invented digest."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from firmwatch import db as store
from firmwatch import sources, sweep
from test_app import env, product, vendor  # noqa: F401  pylint: disable=unused-import

PAGE = "https://downloaders.azurewebsites.net/downloaders/connectx6lx_downloader/downloader.html"
FILE = "https://www.mellanox.example/fw-ConnectX6Lx-rel-26_51_2014.signed.bin.zip"
LTS = "26.51.2014-2026 LTS U1"


@pytest.fixture
def api(monkeypatch):
    """The API: any step asked with something it did not itself list is an error, because the
    real one hangs on that."""
    state = {
        "versions": ["26.9.1000", "26.51.1002", LTS],
        "cards": {
            "26.9.1000": ["MCX631102AN-ADA"],
            "26.51.1002": ["MCX631102AN-ADA", "MCX631432AN-ADA"],
            LTS: ["MCX631102AN-ADA"],
        },
        "sha": hashlib.sha256(b"firmware").hexdigest(),
        "body": None,
    }

    def request(method, url, *, form, **_):
        assert (method, url) == ("POST", PAGE.rsplit("/", 1)[0] + "/helper.php")
        step = form["action"]
        if step != "get_versions":
            cards = state["cards"][form["version"]]
            assert step == "get_distros" or form["distro"] in cards
        answer = {
            "get_versions": lambda: {"versions": state["versions"], "latest": LTS},
            "get_distros": lambda: cards,
            "get_oses": lambda: ["MT_0000000001"],
            "get_arches": lambda: ["x64"],
            "get_download_info": lambda: {"files": [{"url": FILE, "sha": state["sha"]}]},
        }[step]()
        body = json.dumps(answer) if state["body"] is None else state["body"]
        return SimpleNamespace(json=lambda: json.loads(body))

    monkeypatch.setattr(sources.net, "request", request)
    return state


@pytest.mark.parametrize(
    "part, want",
    [
        ("MCX631102AN-ADA", "26.51.2014"),
        ("MCX631102AN-ADAT", "26.51.2014"),  # the part number as printed on the card
        ("mcx631102an-adat", "26.51.2014"),
        ("MCX631432AN-ADAT", "26.51.1002"),  # not in the newest release: the newest that has it
    ],
)
def test_the_newest_release_for_the_card(api, part, want):  # pylint: disable=unused-argument
    assert sources.nvidia(PAGE, part) == want


def test_an_unreadable_release_is_skipped_before_ranking_cards(api):
    api["versions"].append("26." + "1" * 19)
    assert sources.nvidia(PAGE, "MCX631102AN-ADA") == "26.51.2014"


def test_an_unknown_card_or_a_changed_answer_is_a_failed_read(api):
    with pytest.raises(ValueError, match="do not list this part number"):
        sources.nvidia(PAGE, "MCX000000AN-ADAT")
    with pytest.raises(ValueError, match="do not list this part number"):
        sources.nvidia(PAGE, "MCX631102AN-ADA7")  # only a letter may follow NVIDIA's name
    for answer in ({"error": "busy"}, [{"error": "busy"}], []):
        api["cards"][LTS] = answer  # not a reason to fall back to an older release
        with pytest.raises(ValueError, match="new shape"):
            sources.nvidia(PAGE, "MCX631102AN-ADAT")
    api["body"] = "{}"
    with pytest.raises(ValueError, match="new shape"):
        sources.nvidia(PAGE, "MCX631102AN-ADAT")
    api["body"] = ""
    with pytest.raises(ValueError, match="JSON"):
        sources.nvidia(PAGE, "MCX631102AN-ADAT")


def test_the_file_is_kept_only_when_it_matches_the_digest(env, vendor, api):  # noqa: F811
    s, db, state = env
    served, _ = vendor
    card = product(name="Card", reader="nvidia", url=PAGE, pattern="MCX631102AN-ADAT")
    pid = store.add(db, card)
    state["latest"]["Card"] = "26.51.2014"
    served[FILE] = (b"cut short",)
    sweep.run(db, s)
    why = db.one("SELECT file_error FROM products WHERE id = ?", pid)["file_error"]
    assert why == "the file does not match the vendor's SHA-256"
    assert db.one("SELECT COUNT(*) AS n FROM files")["n"] == 0
    assert not [f for f in (s.common.db_path.parent / "files").rglob("*") if f.is_file()]
    served[FILE] = (b"firmware",)
    sweep.run(db, s)
    [kept] = db.all("SELECT * FROM files")
    assert (kept["version"], kept["sha256"]) == ("26.51.2014", api["sha"])


@pytest.mark.parametrize(
    "given, why",
    [
        ({"url": "https://vendor.example/connectx6lx_downloader/"}, "An NVIDIA page"),
        ({"url": PAGE + "?next=https://vendor.example"}, "An NVIDIA page"),
        ({"pattern": ""}, "part number"),
        ({"file": "x"}, "leave File empty"),
    ],
)
def test_a_product_that_cannot_work_is_refused(given, why):
    card = product(name="Card", reader="nvidia", url=PAGE, pattern="MCX631102AN-ADAT")
    store.check(card)
    with pytest.raises(store.Refused, match=why):
        store.check(card | given)

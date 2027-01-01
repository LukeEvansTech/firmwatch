"""Makers' and hosts' logos, and the kinds the product lists are filtered by. All invented."""

import struct
import zlib

import pytest
from fastapi.testclient import TestClient
from firmwatch import db as store
from firmwatch import logos, status
from firmwatch.web import create_app
from test_app import BASE, env, product  # noqa: F401  # pylint: disable=unused-import


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(side=64, tail=b"", height=None):
    """A real black picture; ``tail`` is a comment in it, so two differ."""
    height = side if height is None else height
    rows = zlib.compress((b"\0" + b"\0" * side) * height)
    head = struct.pack(">IIBBBBB", side, height, 8, 0, 0, 0, 0)
    parts = (b"IHDR", head), (b"tEXt", b"Comment\0" + tail), (b"IDAT", rows), (b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunk(*p) for p in parts)


PIXELS = zlib.compress((b"\0" + b"\0" * 64) * 64)
HEAD = chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 0, 0, 0, 0))
FILTER = zlib.compress((b"\x09" + b"\0" * 64) * 64)  # a row filter PNG does not have


def client(s, db):
    return TestClient(create_app(s, db), base_url=BASE, follow_redirects=False)


def send(c, name, picture, replaces="", origin=BASE):
    return c.post(
        "/logos",
        data={"name": name, "replaces": replaces},
        files={"file": ("logo.png", picture, "image/png")},
        headers={"Origin": origin},
    )


def test_a_logo_is_shown_for_its_maker_and_its_host(env):  # noqa: F811
    s, db, _ = env
    one = store.add(
        db,
        product(
            name="Card X",
            reader="none",
            maker="Acme",
            kind="network",
            query="q",
            device_label="a",
            version_label="b",
        ),
    )
    db.run("INSERT INTO devices VALUES (?, 'fw-1 slot2', '1.0')", one)
    c = client(s, db)
    assert send(c, "acme", png(tail=b"maker")).status_code == 303
    assert send(c, "FW-1", png(tail=b"host")).status_code == 303
    p = status.by_id(db, one)
    assert p and p.logo and p.devices[0].logo and p.logo != p.devices[0].logo
    got = c.get(p.logo)
    assert got.content == png(tail=b"maker") and got.headers["content-type"] == "image/png"
    sent = c.get(f"/api/v1/products/{one}").json()
    assert (sent["logo"], sent["kind"]) == (p.logo, "network")
    assert sent["devices"][0]["logo"] == p.devices[0].logo
    for page in ("/products", "/devices"):
        assert p.logo in c.get(page).text
    assert c.get("/logos/none").status_code == 404


def test_a_logo_is_replaced_only_when_it_is_the_one_shown(env):  # noqa: F811
    s, db, _ = env
    c = client(s, db)
    assert send(c, "Acme", png()).status_code == 303
    shown = logos.addresses(db)["acme"].rsplit("/", 1)[1]
    assert send(c, "ACME", png(tail=b"b")).status_code == 409  # already kept
    assert send(c, "Acme", png(tail=b"b"), "stale").status_code == 409
    assert logos.addresses(db)["acme"].endswith(shown)
    assert send(c, "Acme", png(tail=b"b"), shown).status_code == 303
    assert not logos.addresses(db)["acme"].endswith(shown)


@pytest.mark.parametrize(
    "name, picture",
    [
        ("", png()),
        ("Acme ", png()),
        ("Acme", b"<svg onload=alert(1)>"),
        ("Acme", png()[:20]),
        ("Acme", png()[:33]),  # the first part alone
        ("Acme", png()[:-12]),  # without its end
        ("Acme", png()[:-30]),  # cut short
        ("Acme", png().replace(chunk(b"IDAT", PIXELS), b"")),
        ("Acme", png()[:-1] + b"x"),
        (
            "Acme",
            png().replace(HEAD, chunk(b"IHDR", b"\0\0\x4e\x20" * 2 + HEAD[16:21])),
        ),  # 20000 wide
        ("Acme", png().replace(chunk(b"IDAT", PIXELS), chunk(b"IDAT", b""))),  # no pixels
        ("Acme", png().replace(chunk(b"IDAT", PIXELS), chunk(b"IDAT", b"junk"))),
        ("Acme", png().replace(chunk(b"IDAT", PIXELS), chunk(b"IDAT", FILTER))),
        ("Acme", png(tail=b"a").replace(b"Comment\0a", b"Comment\0b")),  # damaged
        ("Acme", png(height=32)),
        ("Acme", png(0)),
        ("Acme", png(2048)),
        ("Acme", png(tail=b"0" * logos.BYTES)),
    ],
)
def test_a_bad_logo_is_refused(env, name, picture):  # noqa: F811
    s, db, _ = env
    assert send(client(s, db), name, picture).status_code == 400
    assert not logos.addresses(db)


def test_one_product_reads_only_its_own_logos(env):  # noqa: F811
    s, db, _ = env
    for name in ("Acme", "Other"):
        logos.save(db, name, png(), "")
    assert list(logos.addresses(db, ["ACME", "fw-1", ""])) == ["acme"]
    one = store.add(db, product(name="Box", reader="none", maker="Acme"))
    assert client(s, db).get(f"/api/v1/products/{one}").json()["logo"]


def test_an_upload_past_the_limit_is_refused_unread(env):  # noqa: F811
    s, db, _ = env
    assert send(client(s, db), "Acme", b"0" * (logos.BYTES * 2)).status_code == 413


def test_two_logos_cannot_share_a_name_that_differs_in_case(env):  # noqa: F811
    s, db, _ = env
    c = client(s, db)
    assert send(c, "Élan", png()).status_code == 303
    assert send(c, "élan", png(tail=b"b")).status_code == 409
    one = store.add(db, product(name="Box", reader="none", maker="STRASSE"))
    assert send(c, "Straße", png()).status_code == 303
    found = status.by_id(db, one)
    assert found and found.logo


def test_a_logo_from_another_site_is_refused(env):  # noqa: F811
    s, db, _ = env
    assert send(client(s, db), "Acme", png(), origin="https://other.example").status_code == 403
    assert not logos.addresses(db)


def test_products_are_filtered_by_kind(env):  # noqa: F811
    s, db, _ = env
    for name, kind in (("Disk A", "drive"), ("Disk B", "drive"), ("Lamp", "home"), ("Box", "")):
        store.add(db, product(name=name, reader="none", kind=kind))
    c = client(s, db)
    page = c.get("/products?kind=drive").text
    assert "Disk A" in page and "Remove Lamp" not in page
    got = c.get("/api/v1/products?kind=drive").json()
    assert [p["name"] for p in got["items"]] == ["Disk A", "Disk B"] and got["total"] == 2
    drives = {"value": "drive", "label": "Drives", "count": 2}
    assert got["kinds"] == [drives, {"value": "home", "label": "Home", "count": 1}]
    assert c.get("/api/v1/products?q=Lamp").json()["kinds"][0]["value"] == "home"


def test_a_kind_off_the_list_is_refused(env):  # noqa: F811
    with pytest.raises(store.Refused):
        store.add(env[1], product(name="Box", reader="none", kind="boat"))


def test_a_maker_with_a_space_around_it_is_refused(env):  # noqa: F811
    with pytest.raises(store.Refused):
        store.add(env[1], product(name="Box", reader="none", maker="Acme "))


def test_a_filter_nothing_matches_can_be_cleared(env):  # noqa: F811
    s, db, _ = env
    store.add(db, product(name="Box", reader="none"))
    page = client(s, db).get("/products?kind=drive").text
    assert '<a class="chip kind" href="/products">All' in page

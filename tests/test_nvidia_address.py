"""The address NVIDIA's downloader gives for a card's file: it is used only when it is a plain
https address. The answers are the API's own shape with an invented digest."""

import hashlib

import pytest
from firmwatch import sources

PAGE = "https://downloaders.azurewebsites.net/downloaders/connectx6lx_downloader/downloader.html"
FILE = "https://www.mellanox.example/fw-ConnectX6Lx-rel-26_51_1002.signed.bin.zip"
SHA = hashlib.sha256(b"firmware").hexdigest()


def answers(monkeypatch, url):
    """The API's steps for one card and one release, with ``url`` as the file's address."""
    steps = {
        "get_versions": {"versions": ["26.51.1002"]},
        "get_distros": ["MCX631102AN-ADA"],
        "get_oses": ["MT_0000000001"],
        "get_arches": ["x64"],
        "get_download_info": {"files": [{"url": url, "sha": SHA}]},
    }
    monkeypatch.setattr(sources, "_nvidia", lambda page, action, **_: steps[action])


@pytest.mark.parametrize("url", [FILE, FILE.ljust(2000, "a")])
def test_a_plain_https_address_is_used(monkeypatch, url):
    answers(monkeypatch, url)
    assert sources.nvidia_file(PAGE, "MCX631102AN-ADAT", "26.51.1002") == (url, SHA)


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://www.mellanox.example/fw.zip", id="http"),
        pytest.param("ftp://www.mellanox.example/fw.zip", id="ftp"),
        pytest.param("HTTPS://www.mellanox.example/fw.zip", id="capitals"),
        pytest.param("//www.mellanox.example/fw.zip", id="no-scheme"),
        pytest.param("https://www.mellanox.example/fw\u00e9.zip", id="accent"),
        pytest.param("https://www.mellanox.example/fw\ud800.zip", id="half-pair"),
        pytest.param("https://www.mellanox.example/a b.zip", id="space"),
        pytest.param("https://www.mellanox.example/a\n.zip", id="line-end"),
        pytest.param("https://www.mellanox.example/a\x00.zip", id="nul"),
        pytest.param("https://", id="nothing-after-the-scheme"),
        pytest.param("https://" + "a" * 2001, id="too-long"),
        pytest.param(FILE.ljust(2001, "a"), id="one-over"),
        pytest.param("https:///file", id="missing-host"),
        pytest.param(FILE.replace("//", "//user@"), id="user"),
        pytest.param(FILE.replace("/fw-", ":bad/fw-"), id="invalid-port"),
        pytest.param(FILE.replace("/fw-", ":65536/fw-"), id="high-port"),
        pytest.param("", id="empty"),
        pytest.param(None, id="none"),
        pytest.param(7, id="number"),
        pytest.param([FILE], id="list"),
    ],
)
def test_any_other_address_is_a_failed_read(monkeypatch, url):
    answers(monkeypatch, url)
    with pytest.raises(ValueError, match="no plain https address") as e:
        sources.nvidia_file(PAGE, "MCX631102AN-ADAT", "26.51.1002")
    assert "mellanox" not in str(e.value)  # the reason is stored and shown: it quotes nothing

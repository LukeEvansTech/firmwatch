"""Version comparison per scheme, and each reader against a saved vendor page."""

import json
import subprocess
from pathlib import Path

import pytest
from firmwatch import sources, versions

FIX = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    "scheme, a, b, want",
    [
        ("dotted", "7.25.2", "7.23", True),
        ("dotted", "7.9", "7.10", False),  # not a string compare
        ("dotted", "01.08.05", "1.08.05", False),  # leading zeros are the same version
        ("dotted", "1.08.01", "01.05.02", True),
        ("dotted", "2.5.5.1", "2.5.3.3", True),
        ("dotted", "v7.2.2", "7.2.2", False),
        ("dotted", "7.2.0", "7.2", False),
        ("lettered", "2.8a", "2.8", True),
        ("lettered", "2.8b", "2.8a", True),
        ("lettered", "2.9", "2.8a", True),
        ("lettered", "2.7", "2.8a", False),
        ("prefixed", "E2010650", "E2010603", True),
        ("prefixed", "VDV10194", "VDV10184", True),
        ("prefixed", "P24", "P28", False),
        # unknown, never older: other lines, other schemes, garbage, missing
        ("prefixed", "E2010650", "VDV10194", None),
        ("prefixed", "E2MU210", "E2MU200", True),
        ("prefixed", "8DV1RA13", "8DV1RA12", True),
        ("hotfix", "26.7.6_3", "26.7.6", True),
        ("hotfix", "26.7.10", "26.7.6_3", True),
        ("hotfix", "26.7.6", "26.7.6_1", False),
        ("hotfix", "26.7.11", "26.7.10p2", True),
        ("hotfix", "26.7.10p2", "26.7.10_1", True),
        ("hotfix", "undefined", "26.7.6", None),
        ("release", "27.0.0-RC.1", "27.0.0-BETA.1", True),
        ("release", "27.0.0", "27.0.0-RC.1", True),  # the final release beats its candidates
        ("release", "27.0.0-RC.1", "25.10.8", True),
        ("release", "25.10.8", "25.10.7", True),
        ("release", "25.10-RC.1", "25.10.0", False),
        ("release", "v3.4.8", "v3.3.8.dev7", True),
        ("release", "3.3.8", "v3.3.8.dev7", True),  # a dev build comes before its release
        ("release", "3.3.8", "3.3.8.dev.", None),
        ("release", "undefined", "25.10.8", None),
        ("dotted", "2.8a", "2.8", None),
        ("dotted", "S107", "1.0", None),
        ("dotted", "", "1.0", None),
        ("lettered", None, "1.0", None),
    ],
)
def test_newer(scheme, a, b, want):
    assert versions.newer(scheme, a, b) is want


def test_newest_skips_what_it_cannot_read():
    assert versions.newest("dotted", ["7.2", "junk", "7.10", "7.9"]) == "7.10"
    assert versions.newest("dotted", ["junk"]) is None


MANY = "9" * 5000  # far past the limit


@pytest.mark.parametrize(
    "scheme, v",
    [
        ("dotted", f"1.{MANY}"),
        ("lettered", f"1.{MANY}a"),
        ("prefixed", f"E{MANY}"),
        ("hotfix", f"26.7.6_{MANY}"),
        ("hotfix", f"{MANY}_1"),
        ("release", f"27.0.0-RC.{MANY}"),
        ("release", f"{MANY}-RC.1"),
        ("dotted", "1." + "9" * 19),  # short enough, but no version has such a number
        ("lettered", "1." + "9" * 19 + "a"),
        ("prefixed", "E" + "9" * 19),
        ("hotfix", "26.7.6_" + "9" * 19),
        ("release", "27.0.0-RC." + "9" * 19),
        ("dotted", "1" + ".1" * 30),  # 61 characters
    ],
)
def test_a_version_past_the_limits_is_unknown(scheme, v):
    assert versions.SCHEMES[scheme](v) is None
    assert versions.newer(scheme, v, "1.0") is None and versions.newer(scheme, "1.0", v) is None
    assert versions.newest(scheme, [v]) is None


def test_a_version_at_the_limits_is_read():
    assert versions.newer("dotted", "1." + "9" * 18, "1.0") is True
    assert versions.newer("dotted", "1" + ".1" * 29 + "1", "1.0") is True  # 60 characters


@pytest.mark.parametrize(
    "v",
    [
        "7.25.2",
        "01.08.05",
        "v2.5.3.3",
        "2.8a",
        "3.7a",
        "E2010650",
        "VDV10194",
        "8DV1RA13",
        "26.7.6_3",
        "26.7.10p2",
        "26.51.2014",
        "25.10.8",
        "27.0.0-BETA.1",
        "27.0.0-RC.1",
        "v3.3.8.dev7",
        "20260811",
        "1.4.2+build.7",
        " E2010650 ",  # every scheme ignores the spaces around a version
        "1" * 60,
    ],
)
def test_a_real_version_passes_the_check_unchanged(v):
    assert versions.checked(v) == v


@pytest.mark.parametrize("v", ["", " ", "1.0 now", "1.0\n", "1/0", "<b>1.0</b>", "1.0é", "1" * 61])
def test_what_cannot_be_a_version_is_refused(v):
    with pytest.raises(ValueError):
        versions.checked(v)


def read(name):
    return (FIX / name).read_text(errors="replace")


def test_mikrotik_feed():
    assert sources.mikrotik(read("mikrotik-stable.txt")) == "7.25.2"
    with pytest.raises(ValueError):
        sources.mikrotik("0.00")


def test_supermicro_both_layouts_from_static_html():
    assert sources.supermicro(read("supermicro-h13sae-mf-bios.html"), "bios") == "2.8a"
    bundle = read("supermicro-h12ssl-i-bmc.html")
    assert sources.supermicro(bundle, "bmc") == "1.08.05"
    assert sources.supermicro(bundle, "bios") == "3.7a"
    with pytest.raises(ValueError):
        sources.supermicro("<html>maintenance</html>", "bios")


def test_apc_summary_card():
    assert sources.apc(read("apc-nmc2.html")) == "7.2.2"
    assert sources.apc(read("apc-nmc3.html")) == "3.6.1.2"
    # the beacon script on the page says snippetVersion=12; scripts are not page text
    with pytest.raises(ValueError):
        sources.apc("<script>window.BOOMR.snippetVersion=12</script>")


def test_only_one_readable_version_comes_back_from_the_pattern_worker(monkeypatch):
    run = subprocess.run
    replies = []

    def search(*args, check=False, **kwargs):
        result = run(*args, check=check, **kwargs)
        replies.append(json.loads(result.stdout))
        return result

    monkeypatch.setattr(subprocess, "run", search)
    page = " ".join(["7.2", "7.10", "7.9", "1" * 61] * 20)
    assert sources.pattern(page, r"([\d.]+)", "dotted") == "7.10"
    assert sources.pattern("A3 A7 B9", r"[AB]\d", "prefixed") == "A7"
    assert replies == ["7.10", "A7"]


def test_ssd_pages_by_the_products_pattern():
    assert sources.pattern(read("solidigm-ka-00099.html"), r"VDV1\d{4}", "prefixed") == "VDV10194"
    assert sources.pattern(read("intel-optane.html"), r"E20\d{5}", "prefixed") == "E2010650"
    with pytest.raises(ValueError):
        sources.pattern(read("intel-optane.html"), r"ZZZ\d+", "prefixed")


def test_truenas_next_picks_the_newest_train_that_is_not_a_nightly(monkeypatch):
    asked = []

    def fetch(url):
        asked.append(url)
        return (FIX / "truenas-27-rc-releases.json").read_text()

    monkeypatch.setattr(sources, "fetch", fetch)
    raw = (FIX / "truenas-trains-v2.json").read_text()  # saved 2026-12-07
    url = "https://update.sys.truenas.net/scale/trains_v2.json"
    assert sources.truenas_next(raw, url) == "27.0.0-RC.1"
    assert asked == ["https://update.sys.truenas.net/scale/TrueNAS-27-RC/releases.json"]


def test_truenas_next_prefers_the_stable_train_once_the_version_ships(monkeypatch):
    monkeypatch.setattr(
        sources, "fetch", lambda url: '{"27.0.0": {}}' if "/TrueNAS-27/" in url else ""
    )
    raw = """{"trains": {
        "TrueNAS-27-RC": {"description": "TrueNAS 27 RC"},
        "TrueNAS-27": {"description": "TrueNAS 27"},
        "TrueNAS-28-Nightlies": {"description": "TrueNAS 28 Nightlies [developer only]"}},
      "trains_redirection": {}}"""
    assert sources.truenas_next(raw, "https://u.example/scale/trains_v2.json") == "27.0.0"

"""Version comparison per scheme, and each reader against a saved vendor page."""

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
        ("hotfix", "undefined", "26.7.6", None),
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


def test_ssd_pages_by_the_products_pattern():
    assert sources.pattern(read("solidigm-ka-00099.html"), r"VDV1\d{4}", "prefixed") == "VDV10194"
    assert sources.pattern(read("intel-optane.html"), r"E20\d{5}", "prefixed") == "E2010650"
    with pytest.raises(ValueError):
        sources.pattern(read("intel-optane.html"), r"ZZZ\d+", "prefixed")

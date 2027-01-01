"""The User-Agent the app sends to vendors."""

import urllib.error

import pytest
from fieldkit import net
from firmwatch import config, sources

FULL = "firmwatch/0.0.0-dev (+https://github.com/LukeEvansTech/firmwatch)"


@pytest.fixture(name="asked")
def _asked(tmp_path, monkeypatch):
    """A vendor that answers only the agents in ``asked["takes"]``; ``asked["by"]`` is who asked."""
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    config.load()
    seen = {"by": [], "takes": set(), "code": 403}

    def get(url, *, user_agent=None, **_):
        assert net.agent() == FULL  # what every other thread sends meanwhile
        seen["by"].append(user_agent or net.agent())
        if seen["by"][-1] not in seen["takes"]:
            raise urllib.error.HTTPError(url, seen["code"], "refused", None, None)
        return b"page"

    monkeypatch.setattr(sources.net, "get_public", get)
    return seen


def test_a_vendor_that_takes_the_full_agent_is_asked_once(asked):
    asked["takes"] = {FULL}
    assert sources.fetch("https://vendor.example/a") == "page"
    assert asked["by"] == [FULL]


def test_a_vendor_that_refuses_the_full_agent_is_asked_again_by_name_alone(asked):
    asked["takes"] = {"firmwatch/0.0.0-dev"}
    assert sources.fetch("https://vendor.example/a") == "page"
    assert asked["by"] == [FULL, "firmwatch/0.0.0-dev"]
    asked["takes"] = {FULL}
    assert sources.fetch("https://vendor.example/b") == "page"
    assert asked["by"][2:] == [FULL]  # the next vendor is asked in full again


def test_a_vendor_that_refuses_both_is_a_failed_read(asked):
    with pytest.raises(urllib.error.HTTPError):
        sources.fetch("https://vendor.example/a")
    assert asked["by"] == [FULL, "firmwatch/0.0.0-dev"]


def test_only_a_refusal_is_asked_again(asked):
    asked["code"] = 500
    with pytest.raises(urllib.error.HTTPError):
        sources.fetch("https://vendor.example/a")
    assert asked["by"] == [FULL]

"""The User-Agent the app sends to vendors."""

import re

from fieldkit import net
from firmwatch import config


def test_the_agent_names_the_app_and_carries_no_link(tmp_path, monkeypatch):
    # Brother's pages (Akamai) answer 403 to an agent with an address in it
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    config.load()
    assert re.fullmatch(r"firmwatch/[\w.+-]+", net.agent())

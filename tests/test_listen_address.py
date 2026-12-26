"""The address ``python -m firmwatch serve`` listens on. No server is started here."""

import pytest
import uvicorn
from firmwatch import __main__ as cli
from firmwatch import web

SETTINGS = ("FIRMWATCH_PUBLIC_URL", "FIRMWATCH_ALLOWED_HOSTS")


@pytest.fixture(name="listened")
def _listened(tmp_path, monkeypatch):
    """The addresses ``serve`` asked the server for, with the app and the server replaced."""
    monkeypatch.setenv("FIRMWATCH_DATA", str(tmp_path))
    hosts = []
    monkeypatch.setattr(web, "create_app", lambda *_a, **_k: None)
    monkeypatch.setattr(uvicorn, "run", lambda _app, **given: hosts.append(given["host"]))
    return hosts


def test_with_no_host_set_only_this_machine_is_answered(listened, capsys):
    assert cli.main(["serve"]) == 0
    assert listened == ["127.0.0.1"]
    said = capsys.readouterr().err
    assert all(name in said for name in SETTINGS)  # the log says what opens it


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FIRMWATCH_PUBLIC_URL", "https://firmwatch.example.test"),
        ("FIRMWATCH_ALLOWED_HOSTS", "firmwatch.example.test"),
    ],
)
def test_with_a_host_set_every_interface_is_listened_on(listened, capsys, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert cli.main(["serve"]) == 0
    assert listened == ["0.0.0.0"]
    assert not any(setting in capsys.readouterr().err for setting in SETTINGS)

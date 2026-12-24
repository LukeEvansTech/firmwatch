"""``python -m firmwatch check`` says how the check went: a partial one also ends with 0."""

from fieldkit import runs
from firmwatch import __main__ as cli
from firmwatch import db as store
from test_app import env, product  # noqa: F401  # pylint: disable=unused-import


def test_a_check_from_the_command_line_says_what_was_read(env, capsys):  # noqa: F811
    _s, db, state = env
    page = {"reader": "pattern", "pattern": r"(\d+)", "url": "https://vendor.example/a"}
    store.add(db, product(name="Board X BMC", **page))
    store.add(db, product(name="Camera hub", **page))
    state["latest"]["Board X BMC"] = "1.4.2"
    assert cli.main(["check", "--no-notify"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Check partial",
        "Board X BMC: ok, 1 item",
        "Camera hub: FAILED (no version on the page)",
    ]
    state["latest"].clear()
    assert cli.main(["check", "--no-notify"]) == 1
    assert capsys.readouterr().out.startswith("Check failed\n")
    with runs.only(db):
        assert cli.main(["check", "--no-notify"]) == 1
    assert "another check is running" in capsys.readouterr().err

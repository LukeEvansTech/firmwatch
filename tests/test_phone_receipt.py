"""A release a phone took is not sent to it again while the alert channel is retried."""

# pylint: disable=redefined-outer-name  # pytest fixtures

import dataclasses

import pytest
from fieldkit import notify, push
from firmwatch import db as store
from firmwatch import sweep
from test_app import bmc, env  # noqa: F401  # pylint: disable=unused-import

SEND = notify.send  # the real one: ``env`` replaces it


@pytest.fixture
def two_ways(env, monkeypatch):  # noqa: F811
    """The real ``notify.send`` over a stand-in channel and phone, with one release announced
    by neither yet. Each answers as ``answers`` says and keeps the body of what it was sent."""
    s, db, state = env
    common = dataclasses.replace(
        s.common, apns_key_id="k", apns_team_id="t", apns_key="key", apns_topic="app.example"
    )
    s = dataclasses.replace(s, common=common)
    answers = {"channel": "failed: a channel refused the message", "phone": 200}
    asked: dict[str, list[str]] = {"channel": [], "phone": []}

    def channel(urls, _title, body, *_a):
        if not urls:
            return "off"
        asked["channel"].append(body)
        return answers["channel"]

    def phone(_db, _common, _title, body, **_k):
        asked["phone"].append(body)
        return [push.Result("device", answers["phone"], "")]

    monkeypatch.setattr(sweep.notify, "send", SEND)
    monkeypatch.setattr(notify, "_apprise", channel)
    monkeypatch.setattr(push, "send", phone)
    bmc(db)
    state["installed"]["fw_info"] = {"node-a": "1.0"}
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s)  # a baseline
    state["latest"]["Board X BMC"] = "1.1"
    return s, db, state, answers, asked


def test_a_phone_that_took_a_release_is_not_sent_it_again_with_the_channel(two_ways):
    s, db, state, answers, asked = two_ways
    run_id = sweep.run(db, s)
    assert db.one("SELECT alerts FROM runs WHERE id = ?", run_id)["alerts"].startswith("failed")
    sweep.run(db, s)  # refused again: the phone is still left out
    answers["channel"] = "sent"
    sweep.run(db, s)
    sweep.run(db, s)  # handled: nobody is told again
    assert (len(asked["channel"]), len(asked["phone"])) == (3, 1)
    state["latest"]["Board X BMC"] = "1.2"
    sweep.run(db, s)
    assert (len(asked["channel"]), len(asked["phone"])) == (4, 2)
    assert asked["phone"][-1].startswith("1.2")


def test_a_newer_release_reaches_the_phone_while_the_channel_still_refuses(two_ways):
    s, db, state, _, asked = two_ways
    sweep.run(db, s)
    state["latest"]["Board X BMC"] = "1.2"
    sweep.run(db, s)
    sweep.run(db, s)
    assert [b.split(" ")[0] for b in asked["phone"]] == ["1.1", "1.2"]
    assert len(asked["channel"]) == 3


def test_a_phone_that_refused_is_tried_again_with_the_channel(two_ways):
    s, db, _, answers, asked = two_ways
    answers["phone"] = 500
    sweep.run(db, s)
    answers["phone"] = 200
    sweep.run(db, s)
    sweep.run(db, s)
    assert (len(asked["channel"]), len(asked["phone"])) == (3, 2)


def test_a_release_the_phone_has_is_handled_once_the_channel_is_removed(two_ways):
    s, db, _, _, asked = two_ways
    sweep.run(db, s)
    s = dataclasses.replace(s, common=dataclasses.replace(s.common, apprise_urls=""))
    run_id = sweep.run(db, s)
    assert db.one("SELECT alerts FROM runs WHERE id = ?", run_id)["alerts"] == "sent"
    assert db.one("SELECT alerted FROM products")["alerted"] == "1.1"
    assert len(asked["phone"]) == 1


def test_a_product_with_a_new_source_forgets_what_the_phone_has(two_ways):
    s, db, _, _, _ = two_ways
    sweep.run(db, s)
    row = db.one("SELECT * FROM products")
    assert row["phoned"] == "1.1"
    store.change(db, row["id"], row["rev"], {"url": "https://vendor.example/new"})
    assert db.one("SELECT phoned FROM products")["phoned"] is None

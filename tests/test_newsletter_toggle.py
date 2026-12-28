"""Who gets the email: everybody who has not turned it off on the Settings page."""

from fastapi.testclient import TestClient
from fieldkit import people
from firmwatch import config, status, sweep
from firmwatch.web import create_app
from test_app import BASE, bmc, env  # noqa: F401  # pylint: disable=unused-import

ME = {people.ACCOUNT: "me", people.EMAIL: "me@example.test"}
KIT = {people.ACCOUNT: "kit", people.EMAIL: "kit@example.test"}


def test_the_mail_goes_to_everybody_who_has_it_on(env, monkeypatch):  # noqa: F811
    _, db, _ = env
    monkeypatch.setenv("FIRMWATCH_SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("FIRMWATCH_MAIL_FROM", "a@example.test")
    monkeypatch.setenv("FIRMWATCH_MAIL_TO", "me@example.test")
    s = config.load()
    client = TestClient(create_app(s, db), base_url=BASE)
    page = client.get("/settings", headers=ME).text
    assert "Opt in to newsletter" in page and "Sent to me@example.test." in page
    assert 'href="/settings"' in client.get("/notifications", headers=ME).text
    kits = client.get("/settings", headers=KIT).text
    assert "Sent to kit@example.test." in kits  # on from the first visit
    to = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a: to.append(a[3]) or "sent")
    monkeypatch.setattr(sweep.notify, "send", lambda *_a, **_k: "off")
    bmc(db)
    due = status.products(db)
    assert sweep.deliver(db, s, due) == "sent"
    client.post("/settings/newsletter", headers=ME)  # an unticked box sends nothing
    assert sweep.deliver(db, s, due) == "sent"
    assert to == ["me@example.test, kit@example.test", "kit@example.test"]
    client.put("/api/v1/email", json={"on": False}, headers=KIT)
    assert sweep.deliver(db, s, due) == "off" and len(to) == 2

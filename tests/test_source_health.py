"""Whether each vendor can still be read, on every surface that says so."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
from fastapi.testclient import TestClient
from firmwatch import sweep
from firmwatch.web import create_app
from test_app import BASE, bmc, env

__all__ = ["env"]  # the fixture, used by name


def test_every_vendor_says_whether_it_can_still_be_read(env):
    s, db, state = env
    bmc(db)
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "See each source" in client.get("/runs").text
    page = client.get("/runs/sources").text
    assert "Board X BMC" in page and "can no longer be read at the last read." in page
    state["latest"]["Board X BMC"] = "1.0"
    sweep.run(db, s)
    found = client.get("/api/v1/source-health/board-x-bmc").json()
    assert found["state"] == "ok"
    assert 'fieldkit_source_state{source="Board X BMC",state="ok"} 1' in client.get("/metrics").text

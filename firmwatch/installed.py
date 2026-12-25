"""What each device runs, read from Prometheus: the fleet exporters already log in to the
devices and publish their firmware as labels (``redfish_firmware_info{node, bmc_version}``).
The app holds no device credential and never contacts a device."""

from __future__ import annotations

from fieldkit import net

from . import versions

# What some exporters publish when they could not read the version.
PLACEHOLDERS = {"undefined", "unknown", "n/a", "none", "null"}
# Seconds one query may take, retry included.
DEADLINE = 60


def _series(prometheus_url: str, query: str) -> list[dict[str, str]]:
    """The label sets of the series the query returns."""
    if not prometheus_url:
        raise ValueError("no Prometheus address is set")
    url = f"{prometheus_url}/api/v1/query"
    try:
        r = net.request(
            "GET", url, params={"query": query}, retry=net.Retry(attempts=2, deadline=DEADLINE)
        )
    except net.RequestError as e:
        # its own text names the host, which is never shown
        why = f"HTTP {e.status}" if e.status else "no answer"
        raise ValueError(f"Prometheus could not be read ({why})") from None
    body = r.json()
    if body.get("status") != "success":
        raise ValueError("Prometheus refused the query")
    return [series.get("metric", {}) for series in body["data"]["result"]]


def read(prometheus_url: str, query: str, device_label: str, version_label: str) -> dict[str, str]:
    """``{device: version}`` for the series the query returns. Raises on a failed read; an
    answer with no series is a failed read too (the query or the exporter is wrong), and so is one
    with a label that cannot be a version."""
    found: dict[str, str] = {}
    for labels in _series(prometheus_url, query):
        device, version = labels.get(device_label, ""), labels.get(version_label, "")
        if device and version and version.lower() not in PLACEHOLDERS:
            found[device] = versions.checked(version)
    if not found:
        raise ValueError("the query found no device with both labels set to a version")
    return found


def latest(prometheus_url: str, query: str, scheme: str) -> str:
    """The newest ``latest`` label across the query's series: for a vendor that publishes its
    releases only to its own devices, which an exporter reads and labels (``reader`` "prometheus").
    """
    found = [labels.get("latest", "") for labels in _series(prometheus_url, query)]
    best = versions.newest(scheme, [v for v in found if v and v.lower() not in PLACEHOLDERS])
    if best is None:
        raise ValueError("the query found no series with a latest label set to a version")
    return best

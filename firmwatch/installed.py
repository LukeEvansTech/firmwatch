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


class IncompleteFleet(ValueError):
    """A query returned devices but did not give one usable version for each."""


def read(prometheus_url: str, query: str, device_label: str, version_label: str) -> dict[str, str]:
    """A successful read replaces every device for the product. Require both labels on
    every series and one unambiguous version per device."""
    found: dict[str, str] = {}
    for labels in _series(prometheus_url, query):
        if not isinstance(labels, dict):
            raise IncompleteFleet("a series has no labels")
        device, version = labels.get(device_label, ""), labels.get(version_label, "")
        if not isinstance(device, str) or not device.strip():
            raise IncompleteFleet("a series has no device label")
        if (
            not isinstance(version, str)
            or not version.strip()
            or version.strip().lower() in PLACEHOLDERS
        ):
            raise IncompleteFleet("a series has no label set to a version")
        try:
            version = versions.checked(version)
        except ValueError as exc:
            raise IncompleteFleet(str(exc)) from exc
        if device in found and found[device].strip() != version.strip():
            raise IncompleteFleet("the query returned conflicting versions for one device")
        found[device] = version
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

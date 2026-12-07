"""What each device runs, read from Prometheus: the fleet exporters already log in to the
devices and publish their firmware as labels (``redfish_firmware_info{node, bmc_version}``).
The app holds no device credential and never contacts a device."""

from __future__ import annotations

from fieldkit import net

# What some exporters publish when they could not read the version.
PLACEHOLDERS = {"undefined", "unknown", "n/a", "none", "null"}


def read(prometheus_url: str, query: str, device_label: str, version_label: str) -> dict[str, str]:
    """``{device: version}`` for the series the query returns. Raises on a failed read; an
    answer with no series is a failed read too (the query or the exporter is wrong)."""
    if not prometheus_url:
        raise ValueError("no Prometheus address is set")
    url = f"{prometheus_url}/api/v1/query"
    r = net.request("GET", url, params={"query": query}, retry=net.Retry(attempts=2))
    body = r.json()
    if body.get("status") != "success":
        raise ValueError("Prometheus refused the query")
    found: dict[str, str] = {}
    for series in body["data"]["result"]:
        labels = series.get("metric", {})
        device, version = labels.get(device_label, ""), labels.get(version_label, "")
        if device and version and version.lower() not in PLACEHOLDERS:
            found[device] = version
    if not found:
        raise ValueError("the query found no device with both labels set to a version")
    return found

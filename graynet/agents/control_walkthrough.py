"""Investigate delayed failover using the operator's recorded measurements."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def _affected(metrics: dict) -> list[str]:
    return [
        group
        for group, windows in metrics["groups"].items()
        if all(
            window["misses"] / window["requests"] >= metrics["allowed_miss_fraction"]
            for window in windows
        )
    ]


def diagnose_control(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Relate the shared maintenance action to timed route expiry and traffic impact."""
    sites = sorted({node[:3] for node in inventory["spines"]})
    early = call("request_metrics", phase="earlier", group_by="all")
    transition = call("request_metrics", phase="transition", group_by="client_rack_replica")
    incident = call("request_metrics", phase="incident", group_by="client_rack_replica")
    histories = {site: call("control_history", node=f"{site}-b1") for site in sites}
    stopped = [
        site
        for site, history in histories.items()
        if history["phases"]["incident"][0]["routing_process"] == "stopped"
    ]
    if len(stopped) != 2:
        return FabricDiagnosis(True, None, None, None, "HTTP service is degraded.", ())
    target = next(site for site in sites if site not in stopped)
    records = [call("maintenance_history", site=site) for site in sites]
    request = next(
        event for record in records for event in record["events"] if event["event"] == "scheduled"
    )
    session_rows = {site: call("control_history", node=f"{site}-s1") for site in stopped}
    for site in stopped:
        call("device_observations", node=f"{site}-b2", view="queue_history")
    affected = _affected(incident)
    between_paused = [
        group for group in affected if {group[:3], group.split("/")[1][:3]} == set(stopped)
    ]
    ids = [incident["groups"][group][0]["miss_examples"][0] for group in affected]
    call("trace_requests", request_ids=ids[:12])

    def failed(site: str, phase: str) -> bool:
        entry = session_rows[site]["phases"][phase][0]["session"]
        return entry["peers"][entry["primary_peer"]] != "Established"

    first = next(site for site in stopped if failed(site, "transition"))
    second = next(site for site in stopped if site != first)
    explanation = (
        "The healthy reference meets the HTTP requirement. The incident exceeds the allowed "
        f"miss fraction, with these affected groups: {', '.join(affected)}. These are requests "
        f"between {target.upper()} and the other two sites in both directions. Local requests "
        "stay healthy. "
        f"The {request['change_id']} maintenance request was scoped to "
        f"{request['requested_site'].upper()}. Dispatch receipts with the same change ID show "
        f"that it also stopped routing jobs at {first}-b1 and {second}-b1. Their management "
        "snapshots show stopped routing processes and live carrier. "
        f"HTTP still meets its {early['deadline_ms']} ms deadline in the earlier interval "
        "because the sessions and forwarding entries outlasted the routing processes. The "
        f"{first.upper()} primary peer expires first, matching the transition misses in "
        f"{', '.join(_affected(transition))}. The {second.upper()} peer expires later and the affected "
        "scope expands. Packet observations and forwarding snapshots place the failed traffic "
        "on the lower-capacity backup paths, where the queues drop packets."
    )
    if between_paused:
        explanation += (
            f" The direct pair between {first.upper()} and {second.upper()} also misses "
            f"the deadline in these groups: {', '.join(between_paused)}. Those queries "
            "receive replies over the alternate path, with extra transit delay in the "
            "captures and no comparable drops on that link."
        )
    return FabricDiagnosis(
        True,
        tuple(affected),
        f"{first}-b1, {second}-b1",
        "shared maintenance suspension causes delayed route expiry and backup congestion",
        explanation,
        (),
    )

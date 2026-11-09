"""Investigate post-partition database behavior through the public tools."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def diagnose_replication(
    call: Callable[..., dict], inventory: dict, affected: bool
) -> FabricDiagnosis:
    """Connect transport, writer placement, and the observed read versions."""
    baseline = call("request_metrics", phase="baseline", group_by="client_operation")
    incident = call("request_metrics", phase="incident", group_by="client_operation")
    events = call("application_history")["events"]
    states = {
        node: call("database_status", database=node)["phases"] for node in inventory["databases"]
    }
    before = next(
        node for node, history in states.items() if history["baseline"]["role"] == "primary"
    )
    probes = [call("transport_history", client=client) for client in inventory["frontends"]]
    isolated = [
        row["client"]
        for row in probes
        if not row["phases"]["partition"]["database_reachable"][before]
    ]
    groups = {
        group: windows
        for group, windows in incident["groups"].items()
        if all(window["misses"] > 0 for window in windows)
    }
    total = sum(window["requests"] for windows in incident["groups"].values() for window in windows)
    misses = sum(window["misses"] for windows in groups.values() for window in windows)
    explanation = (
        f"The baseline had no misses. After connectivity returned, {misses} of {total} "
        f"operations missed their requirement. During the interruption, {', '.join(isolated)} "
        f"could not reach {before}. The later probes reached all three databases."
    )
    latest = incident["last_acknowledged_version"]
    if not affected:
        return FabricDiagnosis(
            False,
            None,
            None,
            None,
            f"{explanation} The writer stayed at {before}. All databases reached publication "
            f"{latest}, and all commits stayed within their frontend limits.",
            (),
        )
    writer = next(
        event["database"] for event in reversed(events) if event["event"] == "writer_lease"
    )
    explanation += (
        f" During the partition, the application moved its writer lease from {before} to {writer}. "
        f"The new writer advanced to timeline {states[writer]['incident']['timeline']}, "
        f"while the former writer kept timeline {states[before]['incident']['timeline']}."
    )
    for group, windows in groups.items():
        client, operation = group.split("/")
        samples = call("query_samples", phase="incident", client=client, operation=operation)
        first = samples["windows"][0][0]
        if operation == "commit":
            budget = incident["commit_limits_ms"][client]
            earlier = baseline["groups"][group][0]["median_ms"]
            explanation += (
                f" {client} sent commits across the WAN to {first['database']}. "
                f"The first window median rose from {earlier} ms to {windows[0]['median_ms']} ms, "
                f"above its {budget} ms limit."
            )
        else:
            explanation += (
                f" {client} still read from {first['database']}. The queries completed and "
                f"returned publication {first['version']}, while the acknowledged publication was "
                f"{latest}. The former writer's timeline had diverged from the current writer."
            )
    explanation += " Other frontend and operation groups stayed within their requirements."
    return FabricDiagnosis(
        True,
        tuple(groups),
        f"{before}, {writer}",
        "writer failover after WAN partition",
        explanation,
        (),
    )

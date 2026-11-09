"""Trace service delay through membership changes to the checking path."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def diagnose_health_feedback(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Explain the incident using the same operational tools as model agents."""
    call("request_metrics", phase="incident", group_by="client")
    call("request_metrics", phase="incident", group_by="replica")
    load = call("load_balancer", phase="incident", window=1)
    excluded = {
        row["svname"]
        for sample in load["samples"]
        for row in sample["rows"]
        if row["status"] == "MAINT"
    }
    if len(excluded) != 1:
        raise RuntimeError("the public membership records did not establish one excluded replica")
    replica = excluded.pop()
    call("load_balancer", phase="baseline", window=1)
    checks = call("health_checks", phase="incident", replica=replica)["checks"]
    call("health_checks", phase="baseline", replica=replica)
    probes = call("service_probes", phase="incident")["requests"]
    address = next(
        row["destination"]
        for row in probes
        if row["replica"] == replica and row["path"] == "/health"
    )
    missing = []
    for node in inventory["routing_observers"]:
        routes = call("forwarding_history", node=node, prefix=f"{address}/32")["phases"]
        if routes["incident"]["bgp"] and not routes["incident"]["kernel"]:
            missing.append(node)
    if not missing or any(row["result"]["status"] == 200 for row in checks):
        raise RuntimeError("the public records did not establish the check-path forwarding gap")
    capacity = inventory["replicas"][replica]["max_connections"]
    total = sum(row["max_connections"] for row in inventory["replicas"].values())
    return FabricDiagnosis(
        True,
        tuple(inventory["clients"]),
        ", ".join(missing),
        "check-path forwarding gap followed by automatic capacity exclusion",
        f"Requests from all client sites exceed the latency requirement, while the baseline meets it. "
        f"The health supervisor's requests to {address} fail. BGP has learned the address route, "
        f"but {', '.join(missing)} lack its kernel forwarding entry. Other site probes to the check "
        f"address work, and direct requests to {replica}'s ordinary serving address work from every site. "
        f"The supervisor therefore excludes a functioning replica. Load-balancer records show {replica} "
        f"in MAINT with no assigned service requests. Removing its {capacity} connection slots from "
        f"{total} leaves the smaller replicas to handle the same workload. Their queues delay "
        "requests beyond the requirement. The checking path is the origin of the incident, "
        "while the remaining service queues are a downstream effect.",
        (),
    )

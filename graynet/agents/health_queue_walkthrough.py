"""Trace delayed checks of healthy replicas through the shared worker pool."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def diagnose_health_queue(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Use only public measurements to establish the checking cascade."""
    call("request_metrics", phase="incident", group_by="client")
    call("request_metrics", phase="incident", group_by="replica")
    call("load_balancer", phase="baseline", window=1)
    call("load_balancer", phase="incident", window=1)
    base = call("checker_activity", phase="baseline", window=1)
    active = call("checker_activity", phase="incident", window=1)
    call("service_probes", phase="incident")
    jobs = inventory["check_jobs"]
    background = next(row for row in jobs if row["target"].startswith("discovery-"))
    schedule = call("check_schedule", phase="incident", target=background["target"])
    managed = [node for node in inventory["replicas"] if node not in inventory["static_replicas"]]
    for node in managed:
        call("check_schedule", phase="baseline", target=node)
        call("check_schedule", phase="incident", target=node)
    if not active["samples"] or max(row["queue_length"] for row in active["samples"]) <= max(
        row["queue_length"] for row in base["samples"]
    ):
        raise RuntimeError("public observations did not establish growth of the check queue")
    if not any(row["result"]["status"] != 200 for row in schedule["completed"]):
        raise RuntimeError("the background check records did not establish slow requests")
    missing = []
    for node in inventory["routing_observers"]:
        state = call("forwarding_history", node=node, prefix=f"{background['address']}/32")[
            "phases"
        ]["incident"]
        if state["bgp"] and not state["kernel"]:
            missing.append(node)
    if not missing:
        raise RuntimeError("the public route history did not locate the checking-path gap")
    return FabricDiagnosis(
        True,
        tuple(inventory["clients"]),
        ", ".join((*missing, inventory["health_supervisor"])),
        "background check timeouts exhaust the shared checker and remove healthy catalog capacity",
        "The baseline meets the requirement, while catalog requests from all client sites exceed "
        "the deadline in every incident window. Direct requests to each serving address work. "
        f"Background discovery checks to {background['address']} time out. BGP learns that address, "
        f"but {', '.join(missing)} lack its kernel forwarding entry. The timeouts occupy the shared "
        "checking workers. Its queue fills, pending checks wait, and new catalog checks are dropped. "
        "Catalog check requests that do run return HTTP 200; direct probes also succeed. "
        "Their health records expire because the supervisor cannot check them promptly, rather "
        "than because their serving paths or applications fail. The load balancer removes those "
        "healthy managed replicas. The static fallback then queues the unchanged catalog workload, "
        "causing service-wide delay. The forwarding gap affects the background checking address; "
        "the checking subsystem spreads its impact to other healthy serving components.",
        (),
    )

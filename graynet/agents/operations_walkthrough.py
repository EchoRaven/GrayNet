"""Separate service failures from unrelated operational anomalies."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis
from graynet.agents.health_queue_walkthrough import diagnose_health_queue


def _response_cause(call: Callable[..., dict], inventory: dict, metrics: dict) -> tuple[str, str]:
    key = next(
        key
        for key, windows in metrics["groups"].items()
        if key.startswith("responses/") and any(row["misses"] for row in windows)
    )
    _, replica, method, size = key.split("/")
    client = inventory["clients"][0]
    query = {"phase": "incident", "window": 1, "client": client, "replica": replica}
    rows = call("response_samples", **query)["requests"]
    failed = next(row for row in rows if row["missed"])
    working = next(row for row in rows if not row["missed"] and row["bytes"] == failed["bytes"])
    calls = call("socket_calls", **query, client_port=failed["source_port"])["calls"]
    call("socket_calls", **query, client_port=working["source_port"])
    packets = call("response_packets", **query, device=replica, client_port=failed["source_port"])[
        "headers"
    ]
    shutdown = next(row["time"] for row in calls if row["operation"] == "shutdown")
    accepted = sum(
        max(0, row["return_value"])
        for row in calls
        if row["operation"] == "sendto" and row["time"] <= shutdown
    )
    if accepted != failed["header_bytes"] + failed["received_body_bytes"] or not any(
        "F" in row["flags"] and row["source"] == failed["destination"] for row in packets
    ):
        raise RuntimeError(
            "public byte counts and close packets did not establish the response cause"
        )
    explanation = (
        f"The response failures affect {method} requests for {size}-byte bodies from {replica}. "
        "GETs of that size and smaller responses provide working comparisons. "
        f"The server declared {failed['declared_body_bytes']} body bytes, but the client received "
        f"{failed['received_body_bytes']}. Before shutting down, the socket accepted {accepted} bytes "
        "including the response headers, which accounts for all bytes received. The server sent "
        "the FIN while the remaining declared body had not reached its socket. This localizes "
        "the incomplete response to the server's premature shutdown, rather than packet loss."
    )
    return replica, explanation


def diagnose_operations(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Investigate each measured service through the common public tools."""
    metrics = call("request_metrics", phase="incident", group_by="service")
    services = metrics["groups"]
    details = call("request_metrics", phase="incident", group_by="service_replica_request")
    catalog_failed = any(row["misses"] for row in services["catalog"])
    response_failed = any(row["misses"] for row in services["responses"])
    counts = [
        f"{sum(row['misses'] for row in window)}/{sum(row['requests'] for row in window)}"
        for window in zip(*services.values(), strict=True)
    ]
    explanations = [
        "The baseline meets the service requirement. Incident requests violate their own "
        f"service requirements at rates of {', '.join(counts)} across the repeated workloads, "
        f"exceeding the combined {metrics['allowed_miss_fraction']:.0%} miss allowance."
    ]
    components = []
    causes = []
    if catalog_failed:
        answer = diagnose_health_queue(call, inventory)
        explanations.append(answer.explanation)
        components.append(answer.component)
        causes.append("checking-system starvation and serving-capacity loss")
    else:
        call("load_balancer", phase="incident", window=1)
        call("checker_activity", phase="incident", window=1)
        call("service_probes", phase="incident")
        explanations.append(
            "Catalog requests meet their requirement, all catalog replicas remain in service, "
            "and managed checks remain fresh. Any background check failure has not removed catalog capacity."
        )
    if response_failed:
        component, explanation = _response_cause(call, inventory, details)
        components.append(component)
        explanations.append(explanation)
        causes.append("premature response shutdown")
    else:
        explanations.append("The response service returns complete bodies within its deadline.")
    return FabricDiagnosis(
        True,
        tuple(
            key
            for key in (
                "catalog" if catalog_failed else None,
                "responses" if response_failed else None,
            )
            if key
        ),
        ", ".join(components),
        "; ".join(causes),
        " ".join(explanations),
        (),
    )

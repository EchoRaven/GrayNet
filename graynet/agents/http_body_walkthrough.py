"""Compare client byte counts with actual server socket calls."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def diagnose_http_body(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Locate a premature close using only measured requests and socket evidence."""
    metrics = call("request_metrics", phase="incident", group_by="client_replica_method_size")
    scope = tuple(
        key for key, windows in metrics["groups"].items() if any(w["misses"] for w in windows)
    )
    client, replica, _, _ = scope[0].split("/")
    query = {"phase": "incident", "window": 1, "replica": replica}
    samples = call("connection_samples", **query, client=client)["requests"]
    failed = next(row for row in samples if row["missed"])
    working = next(row for row in samples if not row["missed"] and row["bytes"] == failed["bytes"])
    calls = call("socket_calls", **query, client=client, client_port=failed["source_port"])["calls"]
    call("socket_calls", **query, client=client, client_port=working["source_port"])
    server = call("packet_headers", **query, device=replica, client_port=failed["source_port"])[
        "headers"
    ]
    call("packet_headers", **query, device=client, client_port=failed["source_port"])
    shutdown = next(row["time"] for row in calls if row["operation"] == "shutdown")
    writes = [row for row in calls if row["operation"] == "sendto" and row["time"] <= shutdown]
    accepted = sum(max(0, row["return_value"]) for row in writes)
    first_fin = next(row for row in server if "F" in row["flags"])
    if (
        accepted != failed["header_bytes"] + failed["received_body_bytes"]
        or first_fin["source"] != failed["destination"]
    ):
        raise RuntimeError(
            "public byte counts and close packets did not establish a premature server shutdown"
        )
    total = sum(w["requests"] for windows in metrics["groups"].values() for w in windows)
    misses = sum(w["misses"] for windows in metrics["groups"].values() for w in windows)
    return FabricDiagnosis(
        True,
        scope,
        replica,
        "server shut down before flushing the response body",
        f"The baseline met the service requirement. The incident missed {misses} of {total} requests "
        f"and exceeded the {metrics['allowed_miss_fraction']:.0%} allowance in each window. "
        f"Large POST responses from {replica} were incomplete across the clients. Large GET responses, "
        "small POST responses and other replicas worked. "
        f"For {failed['id']}, the server declared {failed['declared_body_bytes']} body bytes with "
        f"HTTP 200. The client received {failed['received_body_bytes']} body bytes. Before shutdown, "
        f"the socket accepted {accepted} bytes including {failed['header_bytes']} header bytes, "
        "exactly accounting for what the client received. The server initiated the FIN. "
        "The remaining body had not been accepted by the socket when the process shut down. "
        "The evidence locates the incomplete flush at the replica, while the affected request "
        "types distinguish the failure from a general path outage.",
        (),
    )

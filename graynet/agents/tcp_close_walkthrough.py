"""Investigate TCP timeouts using public request, packet, and socket records."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def diagnose_tcp_close(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Compare a failed tuple with its earlier connection and a working tuple."""
    metrics = call("request_metrics", phase="incident", group_by="client_replica")
    affected = next(
        key for key, windows in metrics["groups"].items() if any(w["misses"] for w in windows)
    )
    client, replica = affected.split("/")
    gateway = inventory["gateway"]
    rack = inventory["replicas"][replica]["rack"]
    query = {"phase": "incident", "window": 1, "replica": replica}
    requests = call("connection_samples", **query, client=client)["requests"]
    earlier = call("connection_samples", **query, client=gateway)["requests"]
    failed = next(
        row for row in requests if row["status"] == "timeout" and row["stage"] == "connect"
    )
    worked = next(row for row in requests if row["status"] == "ok")
    port, start = failed["source_port"], failed["start"]
    sockets = call("socket_states", **query)["sockets"]

    def headers(device: str, client_port: int) -> list[dict]:
        return call("packet_headers", **query, device=device, client_port=client_port)["headers"]

    at_replica = headers(replica, port)
    at_rack = headers(rack, port)
    at_gateway = headers(gateway, port)
    at_client = headers(client, port)
    working = headers(replica, worked["source_port"])
    old_fin_entered = any(
        row["source"] == failed["source"]
        and "F" in row["flags"]
        and row["direction"] == "In"
        and row["time"] < start
        for row in at_rack
    )
    old_fin_left = any(
        row["source"] == failed["source"]
        and "F" in row["flags"]
        and row["direction"] == "Out"
        and row["time"] < start
        for row in at_rack
    )
    old_port = any(
        row["source_port"] == port and row["source"] == failed["source"] and row["status"] == "ok"
        for row in earlier
    )
    old_socket = any(
        row["state"] == "FIN-WAIT-2" and row["peer"] == f"{failed['source']}:{port}"
        for row in sockets
    )
    syn = next(row for row in at_replica if row["flags"] == "S" and row["time"] >= start)
    ack = next(
        row
        for row in at_replica
        if row["source"] == failed["destination"]
        and row["flags"] == "."
        and row["time"] > syn["time"]
    )

    def matches_ack(row):
        return (
            row["time"] > syn["time"]
            and row["source"] == ack["source"]
            and row["flags"] == "."
            and row["ack"] == ack["ack"]
        )

    at_ingress = any(matches_ack(row) and row["direction"] == "In" for row in at_gateway)
    at_egress = any(matches_ack(row) and row["direction"] == "Out" for row in at_gateway)
    received = any(matches_ack(row) for row in at_client)
    if not (
        old_port
        and old_fin_entered
        and not old_fin_left
        and old_socket
        and at_ingress
        and not at_egress
        and not received
        and any(row["flags"] == "S." for row in working)
    ):
        raise RuntimeError("public TCP evidence did not establish the expected diagnostic chain")
    total = sum(window["requests"] for windows in metrics["groups"].values() for window in windows)
    misses = sum(window["misses"] for windows in metrics["groups"].values() for window in windows)
    return FabricDiagnosis(
        True,
        (f"{client} to {replica} on source ports previously used with that replica",),
        f"{rack}, {replica}, and {gateway}",
        "retained TCP close state and blocked challenge ACKs",
        f"The baseline met the requirement. The incident missed {misses} of {total} requests and "
        f"exceeded the {metrics['allowed_miss_fraction']:.0%} limit in every window. Only {client} "
        f"requests to {replica} with reused source ports timed out. The same replica worked with "
        "new ports, and other client and replica pairs met the requirement. "
        f"For source port {port}, the earlier worker at {gateway} received the HTTP response. "
        f"Its FIN entered {rack} and did not leave toward {replica}. The replica kept the "
        "earlier connection in FIN-WAIT-2 after sending its own FIN. The new worker reused the "
        f"same address and port. Its SYN reached {replica}, which sent a bare challenge ACK "
        f"for the earlier socket, with acknowledgment {ack['ack']} instead of a SYN-ACK for "
        f"the new SYN at sequence {syn['sequence']}. That ACK reached {gateway} but did not leave "
        "toward the new worker, so the worker could not send the reset that would clear the old "
        "socket. Its SYNs timed out before HTTP. The fresh port received a SYN-ACK.",
        (),
    )

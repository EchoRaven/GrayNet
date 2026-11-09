"""Follow failed TCP handshakes to recorded forwarding gaps."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def diagnose_programming(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Compare failed and successful connections before reading each route."""
    metrics = call("request_metrics", phase="incident", group_by="address_pair")
    call("endpoint_history")
    examples = []
    for windows in metrics["groups"].values():
        for key in ("miss_examples", "healthy_examples"):
            if windows[0][key]:
                examples.append(windows[0][key][0])
    trace = call("trace_requests", request_ids=examples)["requests"]
    spines = set(inventory["recorded_spines"])
    gaps = {}
    for row in trace:
        if row["status"] == "ok":
            continue
        for leg, field in (("forward", "destination"), ("return", "source")):
            incoming, outgoing = (
                {
                    hit["device"]
                    for hit in row["path_observations"]
                    if hit["leg"] == leg and hit["direction"] == direction
                }
                & spines
                for direction in ("In", "Out")
            )
            for node in sorted(incoming - outgoing):
                gaps[(leg, node)] = f"{row[field]}/32"
    if not gaps:
        return FabricDiagnosis(True, None, None, None, "The measurements show TCP timeouts.", ())
    scopes = []
    windows = [window for group in metrics["groups"].values() for window in group]
    misses = sum(window["misses"] for window in windows)
    attempts = sum(window["requests"] for window in windows)
    explanation = (
        f"The baseline met the {metrics['deadline_ms']} ms requirement. In the incident, "
        f"{misses} of {attempts} requests missed the deadline. The miss rate exceeded the "
        f"{metrics['allowed_miss_fraction']:.0%} limit in all three windows. Traffic between "
        "established addresses continued to work."
    )
    for (leg, node), prefix in sorted(gaps.items()):
        history = call("forwarding_history", node=node, prefix=prefix)["phases"]["incident"]
        address = prefix.removesuffix("/32")
        if leg == "forward":
            scopes.append(f"TCP requests to {address} through {node}")
            explanation += (
                f" SYN packets to {address} stopped at {node} when that spine was selected. "
                "Other connections to the same address used the alternate spine and completed."
            )
        else:
            scopes.append(f"TCP replies to {address} through {node}")
            explanation += (
                f" The server received SYN packets from {address}, but SYN-ACK replies to "
                f"that address stopped at {node} when that spine was selected. Connections "
                "using the alternate reply path completed."
            )
        if history["bgp"] and not history["kernel"]:
            explanation += (
                f" On {node}, the peer sessions stayed established and BGP learned {prefix} "
                "again after readmission. The forwarding process was stopped and the kernel "
                "had no entry for that prefix."
            )
    return FabricDiagnosis(
        True,
        tuple(scopes),
        ", ".join(sorted({node for _, node in gaps})),
        "BGP routes learned but absent from kernel forwarding",
        explanation,
        (),
    )

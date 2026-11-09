"""Diagnose DNS route changes using the public fabric tools."""

from collections.abc import Callable
from ipaddress import IPv4Network

from graynet.agents.base import FabricDiagnosis


def _query_path(row: dict) -> list[str]:
    return list(
        dict.fromkeys(
            hop["router"]
            for hop in row["path"]
            if hop["leg"] == "query" and hop["direction"] == "In"
        )
    )


def diagnose_dns(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Trace slow and lost requests and compare routes at both ends of a detour."""
    metrics = call("request_metrics", phase="incident", group_by="client_resolver")
    groups = {name: windows[0] for name, windows in metrics["groups"].items()}
    failed = {name: row for name, row in groups.items() if row["misses"]}
    traces = call("trace_dns", query_ids=[row["miss_examples"][0] for row in failed.values()])
    slow = [row for row in traces["queries"] if row["status"] == "ok"]
    lost = [row for row in traces["queries"] if row["status"] == "timeout"]
    components = []
    causes = []
    report = [
        f"The service violates its {metrics['deadline_ms']} ms deadline. "
        f"These groups missed it: {', '.join(failed)}. The other client and address groups "
        "met the requirement."
    ]
    if slow:
        row = slow[0]
        routers = _query_path(row)
        crossing = next(
            (
                (before, after)
                for before, after in zip(routers, routers[1:], strict=False)
                if before.split("-")[0] != after.split("-")[0]
            ),
            None,
        )
        if crossing is not None:
            receiver, exporter = crossing
            prefix = str(IPv4Network(f"{row['destination']}/24", strict=False))
            call("dns_route", phase="baseline", node=receiver, prefix=prefix)
            current = call("dns_route", phase="incident", node=receiver, prefix=prefix)
            call("dns_route", phase="incident", node=exporter, prefix=prefix)
            origin_router = routers[-1]
            origin = call("dns_route", phase="baseline", node=origin_router, prefix=prefix)
            selected = next((route for route in current["bgp_paths"] if route["selected"]), None)
            if selected and selected["as_path"].split()[-1:] == [str(origin["asn"])]:
                components.append(exporter)
                causes.append("aggregate route leak")
                report.append(
                    f"{exporter} exported the peer-learned {prefix} route to {receiver}, "
                    f"retaining the authorized origin {origin_router} (AS{origin['asn']}). "
                    f"Queries from {row['client']} follow the detour to {origin_router}; "
                    f"the trace for {row['destination']} still gets a reply, but it takes "
                    f"{row['latency_ms']} ms."
                )
    if lost:
        row = lost[0]
        terminal = _query_path(row)[-1]
        prefix = f"{row['destination']}/32"
        route = call("dns_route", phase="incident", node=terminal, prefix=prefix)
        if route["forwarding"][row["destination"]].get("type") == "blackhole":
            direct = [item for item in lost if item["client"][:3] == terminal[:3]]
            if direct:
                client_router = inventory["clients"][direct[0]["client"]]["router"]
                call("dns_route", phase="incident", node=client_router, prefix=prefix)
            components.append(terminal)
            causes.append("more-specific route hijack")
            report.append(
                f"{terminal} originates the unauthorized {prefix} and discards packets there. "
                f"The more specific route wins over the resolver aggregate inside {terminal[:3].upper()}. "
                f"These groups timeout for that address: {', '.join(item['client'] for item in lost)}."
            )
            remote = [item for item in lost if item["client"][:3] != terminal[:3]]
            if remote and slow:
                client = remote[0]["client"]
                edge = inventory["clients"][client]["router"]
                local = call("dns_route", phase="incident", node=edge, prefix=prefix)
                if not local["bgp_paths"]:
                    report.append(
                        f"{client} has no {prefix} at its access router. Its leaked aggregate "
                        f"still takes the query into {terminal[:3].upper()}, where longest prefix "
                        f"selection picks the unauthorized route and forwards to {terminal}. "
                        f"The other resolver address does not match the host route, so it "
                        f"completes along the longer path."
                    )
    return FabricDiagnosis(
        True,
        tuple(failed),
        ", ".join(components) or None,
        ", ".join(causes) or None,
        " ".join(report),
        (),
    )

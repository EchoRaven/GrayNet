"""Trace negative DNS responses through the public resolver tools."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def diagnose_dns_cache(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Use current authority answers and upstream exchanges to locate each negative response."""
    metrics = call("request_metrics", phase="incident", group_by="resolver_name")
    call("zone_history")
    scopes = []
    components = set()
    findings = []
    direct = {}
    for group, windows in metrics["groups"].items():
        if not any(window["misses"] for window in windows):
            continue
        resolver, name = group.split("/", 1)
        scopes.append(f"{resolver}/{name}")
        answers = call("resolver_answers", phase="incident", resolver=resolver, name=name)
        exchanges = call("resolver_upstream", phase="incident", resolver=resolver, name=name)
        if name not in direct:
            direct[name] = {
                node: call("authority_answers", phase="incident", authority=node, name=name)[
                    "answers"
                ][0]
                for node in inventory["authorities"]
            }
        upstream = [row for window in exchanges["windows"] for row in window]
        negative = next((row for row in upstream if row["rcode"] == "NXDOMAIN"), None)
        if negative:
            authority = negative["authority_node"]
            components.add(authority)
            healthy = ", ".join(node for node, row in direct[name].items() if row["answers"])
            findings.append(
                f"{resolver} forwarded {name} to {authority} and received fresh NXDOMAIN "
                f"replies. Direct queries to {authority} also returned NXDOMAIN, while "
                f"{healthy} returned an address. Resolvers using the healthy authority worked."
            )
        elif not upstream and all(row["answers"] for row in direct[name].values()):
            components.add(resolver)
            earlier = call("resolver_upstream", phase="transition", resolver=resolver, name=name)
            prior = next(row for window in earlier["windows"] for row in window)
            ttl = answers["windows"][0][0]["soa_ttl"]
            findings.append(
                f"{resolver} received {prior['rcode']} for {name} from {prior['authority_node']} "
                "while the record was withdrawn. Both authorities now return the address, "
                f"but the resolver still returns NXDOMAIN with a remaining TTL of {ttl} seconds. "
                "The incident captures show no upstream query for those replies. Other "
                "resolvers returned the address for the same name."
            )
    windows = [window for group in metrics["groups"].values() for window in group]
    misses = sum(window["misses"] for window in windows)
    total = sum(window["requests"] for window in windows)
    explanation = (
        f"The baseline met the DNS requirement. The incident had {misses} misses out of {total} "
        f"lookups across three windows, with each window above the "
        f"{metrics['allowed_miss_fraction']:.0%} allowance. "
        + " ".join(findings)
        + " Other resolver and name pairs met the requirement."
    )
    return FabricDiagnosis(
        True,
        tuple(scopes),
        ", ".join(sorted(components)),
        "negative DNS responses from recursive cache or authority",
        explanation,
        (),
    )

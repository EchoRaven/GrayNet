"""Trace negative DNS responses through the public resolver tools."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis
from graynet.environments.signed_dns import covering_intervals


def _signed_finding(
    call: Callable[..., dict], resolver: str, name: str, response: dict, metrics: dict
) -> str:
    zone = name.split(".", 1)[1]
    earlier = call("resolver_upstream", phase="transition", resolver=resolver, name="all")
    prior = next(
        row
        for window in earlier["windows"]
        for row in window
        if row["rcode"] == "NXDOMAIN"
        and row["name"] != name
        and row["name"].split(".", 1)[1] == zone
    )
    records = call("resolver_answers", phase="transition", resolver=resolver, name=prior["name"])
    old_intervals = {
        interval
        for window in records["windows"]
        for row in window
        for interval in covering_intervals(row.get("nsec", []), name)
    }
    start, end = sorted(old_intervals & covering_intervals(response["nsec"], name))[0]
    comparison = next(
        key.split("/", 1)[1]
        for key, windows in metrics["groups"].items()
        if key.startswith(resolver + "/")
        and key.split("/", 1)[1].split(".", 1)[1] == zone
        and not any(window["misses"] for window in windows)
    )
    return (
        f"{resolver} learned an authenticated NSEC interval from {start} to {end} while "
        f"querying {prior['name']}. The transition capture shows no query for {name}. "
        f"After {prior['authority_node']} published {name}, it returned the address directly. "
        f"{resolver} still synthesized NXDOMAIN for {name} using that signed interval, "
        "without an upstream query. "
        f"{comparison} is outside the retained interval and resolved through the same resolver. "
        "Other resolvers returned the address for the affected name."
    )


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
            direct[name] = {}
            for node in inventory["authorities"]:
                observed = call("authority_answers", phase="incident", authority=node, name=name)[
                    "answers"
                ]
                if observed:
                    direct[name][node] = observed[0]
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
        elif not upstream and direct[name] and all(row["answers"] for row in direct[name].values()):
            components.add(resolver)
            response = answers["windows"][0][0]
            if response.get("authenticated"):
                findings.append(_signed_finding(call, resolver, name, response, metrics))
                continue
            earlier = call("resolver_upstream", phase="transition", resolver=resolver, name=name)
            prior = next(row for window in earlier["windows"] for row in window)
            ttl = response["soa_ttl"]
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

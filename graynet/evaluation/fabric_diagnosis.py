"""Evaluate separate fabric claims against truth and cited operational evidence."""

import json
from collections import Counter
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from typing import Literal

from graynet.agents.base import FabricDiagnosis
from graynet.evaluation.integrity import audit_evidence

Outcome = Literal["correct", "incorrect", "unsupported", "uncertain", "not_applicable"]


@dataclass(frozen=True)
class FabricFinding:
    """Describe a traffic scope supported by the sampled requests."""

    traffic: tuple[str, ...] | None
    component: str
    mechanism: str
    explanation: str


@dataclass(frozen=True)
class FabricDiagnosisScore:
    """Keep the separate conclusions and observation checks in the result."""

    service_impact: Outcome
    affected_traffic: Outcome
    fault_location: Outcome
    mechanism: Outcome
    evidence_support: dict[str, bool | None]


def service_impact(trace: list[dict]) -> bool | None:
    """Check for a repeatable change from healthy service across measured windows."""
    reports = {
        entry["result"]["phase"]: entry["result"]
        for entry in trace
        if entry["tool"] == "request_metrics"
    }
    if not {"baseline", "incident"} <= reports.keys():
        return None
    allowed = reports["baseline"]["allowed_miss_fraction"]
    # The tool groups partition the same workload. Combine request counts
    # within each window so differently sized groups retain their weight.
    base, active = [
        [
            sum(row["misses"] for row in window) / sum(row["requests"] for row in window)
            for window in zip(*reports[name]["groups"].values(), strict=True)
        ]
        for name in ("baseline", "incident")
    ]
    if min(len(base), len(active)) < 3 or any(value >= allowed for value in base):
        return None
    votes = [value >= allowed for value in active]
    if required := reports["incident"].get("windows_to_violate"):
        return sum(votes) >= required
    if all(votes):
        return True
    if not any(votes):
        return False
    return None


def observed_devices(row: dict, leg: str, direction: str) -> set[str]:
    """Return devices that actually observed this connection leg."""
    return {
        item["device"]
        for item in row["path_observations"]
        if item["leg"] == leg and item["direction"] == direction
    }


def egress_links(row: dict) -> set[str]:
    """Return observed egress interfaces for the TCP handshake response."""
    return {
        f"{item['device']}:{item['interface']}"
        for item in row["path_observations"]
        if item["leg"] == "return" and item["direction"] == "Out"
    }


def _observed_prefix(trace: list[dict], failed: list[dict], healthy: list[dict]) -> str | None:
    destinations = {IPv4Address(row["destination"]) for row in failed}
    comparisons = {IPv4Address(row["destination"]) for row in healthy}
    observed_routers = set().union(*(observed_devices(row, "forward", "In") for row in failed))
    networks = {
        IPv4Network(prefix)
        for entry in trace
        if entry["tool"] == "device_observations"
        and entry["arguments"]["view"] == "show_routes"
        and entry["result"].get("exit_code") == 0
        and entry["arguments"]["node"] in observed_routers
        for prefix in json.loads(entry["result"]["stdout"])
    }
    candidates = [
        network
        for network in networks
        if all(address in network for address in destinations)
        and not any(address in network for address in comparisons)
    ]
    return str(max(candidates, key=lambda network: network.prefixlen)) if candidates else None


def _forwarding_findings(
    trace: list[dict], failed: list[dict], healthy: list[dict]
) -> list[FabricFinding]:
    # A terminal device saw the SYN arrive without forwarding it.
    terminal: dict[str, list[dict]] = {}
    for row in failed:
        for node in observed_devices(row, "forward", "In") - observed_devices(
            row, "forward", "Out"
        ):
            terminal.setdefault(node, []).append(row)
    findings = []
    for node, rows in terminal.items():
        client_racks = {row["client_rack"] for row in rows}
        services = {row["service"] for row in rows}
        if {row["replica_rack"] for row in rows} == {node}:
            comparisons = {
                row["service"]
                for row in healthy
                if row["client_rack"] in client_racks and row["replica_rack"] != node
            }
            if len(rows) >= 2 and services & comparisons:
                prefix = _observed_prefix(trace, rows, healthy) if len(services) >= 2 else None
                destination = f"prefix {prefix}" if prefix else f"rack {node}"
                findings.append(
                    FabricFinding(
                        (f"destination-prefix:{prefix}",) if prefix else None,
                        node,
                        "packet_loss",
                        f"Repeated requests to {destination} reached {node}, "
                        "but their SYN packets were not observed leaving it.",
                    )
                )
        elif len(client_racks) >= 2 and len({row["replica_rack"] for row in rows}) >= 2:
            if len(services) == 1 and any(
                row["service"] in services and node not in observed_devices(row, "forward", "In")
                for row in healthy
            ):
                service = next(iter(services))
                findings.append(
                    FabricFinding(
                        (f"service:{service}", f"forward-via:{node}"),
                        node,
                        "packet_loss",
                        f"{service} SYN packets from multiple racks arrived at {node} "
                        "without an observed egress. Comparable requests on the other path succeeded.",
                    )
                )
    return findings


def _processing_findings(
    failed: list[dict], healthy: list[dict], deadline: float
) -> list[FabricFinding]:
    replicas = Counter(
        row["replica"]
        for row in failed
        if row["processing_ms"] is not None
        and row["processing_ms"] > deadline
        and row["replica_rack"] in observed_devices(row, "forward", "Out")
        and row["replica_rack"] in observed_devices(row, "return", "In")
    )
    return [
        FabricFinding(
            (f"replica:{node}",),
            node,
            "delay",
            f"Requests reached {node}, and its processing time exceeded the request deadline. "
            "The other replica of the same service responded normally.",
        )
        for node, count in replicas.items()
        if count >= 2
        and any(
            row["replica"] != node
            and row["service"] in {item["service"] for item in failed if item["replica"] == node}
            for row in healthy
        )
    ]


def _congestion_findings(
    trace: list[dict], failed: list[dict], healthy: list[dict]
) -> list[FabricFinding]:
    queue_windows = {
        (link, index)
        for entry in trace
        if entry["tool"] == "device_observations" and entry["arguments"]["view"] == "queue_activity"
        for index, window in enumerate(entry["result"]["windows"])
        for link, counters in window.items()
        if counters["drops"] > 0 and counters["overlimits"] > 0
    }
    queues = Counter(link for link, _ in queue_windows)
    return [
        FabricFinding(
            (f"return-via:{link}",),
            link,
            "congestion",
            f"Responses from both services traversed {link} where queue counters "
            "repeatedly registered drops and exceeded the service rate. "
            "Comparable responses on other interfaces succeeded.",
        )
        for link, windows in queues.items()
        if windows >= 2
        and {row["service"] for row in failed if link in egress_links(row)} == {"api", "catalog"}
        and {row["service"] for row in healthy if link not in egress_links(row)}
        == {"api", "catalog"}
    ]


def traffic_findings(trace: list[dict]) -> list[FabricFinding]:
    """Find causal signatures in repeated observations of affected and healthy traffic."""
    deadline = next(
        (
            entry["result"]["deadline_ms"]
            for entry in trace
            if entry["tool"] in ("request_metrics", "trace_requests", "http_probe")
            and entry["result"].get("deadline_ms") is not None
        ),
        None,
    )
    requests = {
        row["id"]: row
        for entry in trace
        if entry["tool"] in ("trace_requests", "http_probe")
        for row in entry["result"]["requests"]
    }
    failed = [
        row
        for row in requests.values()
        if row["status"] != "ok" or (deadline is not None and row["latency_ms"] > deadline)
    ]
    healthy = [
        row
        for row in requests.values()
        if row["status"] == "ok" and (deadline is None or row["latency_ms"] <= deadline)
    ]
    return [
        *_forwarding_findings(trace, failed, healthy),
        *(_processing_findings(failed, healthy, deadline) if deadline is not None else []),
        *_congestion_findings(trace, failed, healthy),
    ]


def _grade(claim, expected, support: bool | None, *, applicable: bool = True) -> Outcome:
    if claim is None:
        return "uncertain" if applicable else "not_applicable"
    if claim != expected:
        return "incorrect"
    return "correct" if support else "unsupported"


def score_fabric_diagnosis(
    answer: FabricDiagnosis,
    trace: list[dict],
    *,
    expected_impact: bool,
    expected_scope: tuple[str, ...] | None,
    expected_component: str | None,
    expected_mechanism: str | None,
) -> FabricDiagnosisScore:
    """Award credit only when the expected conclusion follows from cited evidence."""
    if not audit_evidence(answer, trace)["passed"]:
        raise ValueError("fabric scoring requires valid observation references")
    cited = [entry for entry in trace if entry.get("observation_id") in answer.evidence]
    findings = traffic_findings(cited)
    scope = frozenset(answer.affected_traffic) if answer.affected_traffic is not None else None
    support = {
        "service_impact": None
        if answer.detected is None
        else answer.detected == service_impact(cited),
        "affected_traffic": None
        if scope is None
        else any(
            item.traffic is not None and scope == frozenset(item.traffic) for item in findings
        ),
        "fault_location": None
        if answer.component is None
        else any(answer.component == item.component for item in findings),
        "mechanism": None
        if answer.mechanism is None
        else any(answer.mechanism == item.mechanism for item in findings),
    }
    return FabricDiagnosisScore(
        _grade(answer.detected, expected_impact, support["service_impact"]),
        _grade(
            scope,
            frozenset(expected_scope) if expected_scope else None,
            support["affected_traffic"],
            applicable=expected_impact,
        ),
        _grade(
            answer.component,
            expected_component,
            support["fault_location"],
            applicable=expected_impact,
        ),
        _grade(
            answer.mechanism, expected_mechanism, support["mechanism"], applicable=expected_impact
        ),
        support,
    )

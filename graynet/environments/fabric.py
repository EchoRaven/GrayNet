"""HTTP workloads and private case admission for a multi-rack fabric."""

import json
import math
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Network
from typing import Any

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_capture import attach_paths, capture_connections
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

HTTP = "/opt/graynet/http_workload.py"
FAULT_TABLE = "graynet_fault"
SERVICE_PORTS = {"api": 8080, "aux": 8081}
SLO_FLOOR_MS = 30
REQUEST_TIMEOUT = 0.45


def percentile95(values: list[float]) -> float:
    """Return the nearest-rank 95th percentile."""
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def missed(row: dict, limit_ms: float) -> bool:
    return row["status"] != "ok" or row["latency_ms"] > limit_ms


def ingress_spines(row: dict, spines: set[str], leg: str = "forward") -> set[str]:
    """Find spines that received the recorded SYN or SYN-ACK."""
    return {
        hit["device"]
        for hit in row["path_observations"]
        if hit["device"] in spines and hit["leg"] == leg and hit["direction"] == "In"
    }


class FabricBackend(ContainerlabBackend):
    """Deploy the fabric and verify HTTP impact independently of diagnosis."""

    def __init__(self, case: CaseDefinition):
        self._initialize_lab(case)
        assert self.network.hosts is not None
        self.hosts = self.network.hosts
        self.clients = {name: host for name, host in self.hosts.items() if host.role == "client"}
        self.replicas = {
            name: host for name, host in self.hosts.items() if host.role in SERVICE_PORTS
        }
        self.racks = {host.rack for host in self.hosts.values()}
        self.spines = set(self.network.policy.routers) - self.racks
        if (
            len(self.spines) < 2
            or len({host.rack for host in self.clients.values()}) < 2
            or not self.replicas
        ):
            raise ValueError(
                "the HTTP fabric requires redundant spines, clients in multiple racks, and replicas"
            )
        if (
            case.validation.metric != "request_miss_fraction"
            or not 3 <= case.validation.min_samples <= 10
        ):
            raise ValueError("HTTP fabric cases require request_miss_fraction and 3 to 10 windows")
        self.kind = case.fault["kind"]
        self.target = case.fault.get("node")
        if self.kind == "spine_loss":
            valid = set(case.fault) == {"kind", "node"} and self.target in self.spines
        elif self.kind == "slow_replica":
            delay = case.fault.get("delay_ms")
            valid = (
                set(case.fault) == {"kind", "node", "delay_ms"}
                and self.target in self.replicas
                and self.replicas[self.target].role == "api"
                and type(delay) is int
                and REQUEST_TIMEOUT * 1000 < delay <= 2000
            )
        else:
            valid = case.fault == {"kind": "none"}
        if not valid:
            raise ValueError("invalid HTTP fabric fault")
        self.namespaces: dict[str, str] = {}
        self.limit_ms: float | None = None
        self.sequence = 0
        self.active = False

    def deploy(self, case: CaseDefinition) -> None:
        self._deploy_lab(case)
        self._wait_for_routing()
        for node in sorted(self.network.policy.routers):
            pid = run_process(
                ["docker", "inspect", "--format", "{{.State.Pid}}", self._container(node)],
                timeout=5,
            ).stdout.strip()
            if not pid.isdecimal() or int(pid) <= 0:
                raise CommandError(f"missing router namespace for {node}")
            self.namespaces[node] = pid
        for node, host in self.replicas.items():
            port = str(SERVICE_PORTS[host.role])
            self._docker(node, "python3", HTTP, "serve", host.address, port, detached=True)
        for node, host in self.replicas.items():
            self._wait_http(node, host.address, SERVICE_PORTS[host.role])
        self.evidence["post_deploy"] = self._routing()

    def _wait_http(self, node: str, address: str, port: int) -> None:
        check = (
            "import sys, urllib.request; "
            "assert urllib.request.urlopen(sys.argv[1], timeout=0.5).read() == b'ok'"
        )
        for _ in range(20):
            try:
                self._docker(
                    node, "python3", "-c", check, f"http://{address}:{port}/health", timeout=2
                )
                return
            except CommandError:
                time.sleep(0.15)
        raise CommandError(f"HTTP service did not start on {node}")

    def _routing(self) -> dict[str, Any]:
        bgp = {node: self._bgp_summary(node) for node in self.namespaces}
        routes = {
            node: json.loads(self._ns(node, "ip", "-j", "route", "show"))
            for node in sorted(self.racks)
        }
        for node, table in routes.items():
            installed = {row.get("dst") for row in table if row.get("protocol") == "bgp"}
            expected = {
                str(IPv4Network(f"{host.address}/24", strict=False))
                for host in self.hosts.values()
                if host.rack != node
            }
            if not expected <= installed:
                raise CommandError(
                    f"missing remote rack routes on {node}: {sorted(expected - installed)}"
                )
        return {"bgp": bgp, "routes": routes}

    def _ns(self, node: str, *command: str) -> str:
        return run_process(
            ["nsenter", "-t", self.namespaces[node], "-n", *command], timeout=10
        ).stdout

    def _batch(self, client: str) -> list[dict]:
        source = self.clients[client]
        requests = []
        for _ in range(8):
            for replica, destination in self.replicas.items():
                self.sequence += 1
                if self.sequence > 45000:
                    raise CommandError("HTTP request port range exhausted")
                requests.append(
                    {
                        "id": f"req-{self.sequence:05d}",
                        "client": client,
                        "client_rack": source.rack,
                        "source": source.address,
                        "source_port": 20000 + self.sequence,
                        "replica": replica,
                        "replica_rack": destination.rack,
                        "destination": destination.address,
                        "service": "api" if destination.role == "api" else "catalog",
                        "port": SERVICE_PORTS[destination.role],
                    }
                )
        return requests

    def _request(self, node: str, batch: list[dict]) -> list[dict]:
        raw = self._docker(
            node, "python3", HTTP, "batch", json.dumps(batch), str(REQUEST_TIMEOUT), timeout=20
        )
        rows = json.loads(raw)
        if len(rows) != len(batch) or any(
            any(row.get(key) != value for key, value in sent.items())
            or row.get("status") not in {"ok", "timeout", "transport_error", "http_error"}
            or not isinstance(row.get("latency_ms"), (int, float))
            or not math.isfinite(row["latency_ms"])
            or row["latency_ms"] < 0
            for row, sent in zip(rows, batch, strict=True)
        ):
            raise CommandError(f"invalid HTTP workload results from {node}")
        return rows

    def _window(self) -> dict:
        batches = {node: self._batch(node) for node in self.clients}
        with capture_connections(self.namespaces) as captures:
            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                futures = [
                    pool.submit(self._request, node, batch) for node, batch in batches.items()
                ]
                rows = [row for future in futures for row in future.result()]
        attach_paths(rows, captures)
        return {"requests": rows, "captures": captures, "routing": self._routing()}

    def inject(self, case: CaseDefinition) -> None:
        if self.kind == "none":
            return
        self.active = True
        if self.kind == "spine_loss":
            self._ns(self.target, "nft", "add", "table", "inet", FAULT_TABLE)
            self._ns(
                self.target,
                "nft",
                "add",
                "chain",
                "inet",
                FAULT_TABLE,
                "forward",
                "{ type filter hook forward priority 0; policy accept; }",
            )
            self._ns(
                self.target,
                "nft",
                "add",
                "rule",
                "inet",
                FAULT_TABLE,
                "forward",
                "tcp",
                "dport",
                "8080",
                "counter",
                "drop",
            )
        elif self.kind == "slow_replica":
            self._set_delay(case.fault["delay_ms"])

    def _set_delay(self, delay_ms: int) -> None:
        self._docker(
            self.target,
            "python3",
            "-c",
            "import sys; from pathlib import Path; "
            "Path('/tmp/graynet-http-delay-ms').write_text(sys.argv[1])",
            str(delay_ms),
        )

    def recover(self, case: CaseDefinition) -> None:
        if not self.active:
            return
        if self.kind == "spine_loss":
            self._ns(self.target, "nft", "delete", "table", "inet", FAULT_TABLE)
        elif self.kind == "slow_replica":
            self._set_delay(0)
        self.active = False

    def teardown(self, case: CaseDefinition) -> None:
        if self.owned:
            self._destroy_lab(case)

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        return self._measure_phase(phase)

    def _measure_phase(self, phase: str) -> list[float]:
        evidence = self.evidence["phases"][phase] = {"windows": []}
        for _ in range(self.case.validation.min_samples):
            evidence["windows"].append(self._window())
        if phase == "baseline":
            good = [row["latency_ms"] for row in self.rows(phase) if row["status"] == "ok"]
            if not good:
                raise CommandError("no successful baseline requests")
            self.limit_ms = max(SLO_FLOOR_MS, 3 * percentile95(good))
        if self.active and self.kind == "spine_loss":
            evidence["injector_counter"] = self._ns(
                self.target, "nft", "list", "table", "inet", FAULT_TABLE
            )
        evidence["replica_logs"] = {node: self._read_replica_log(node) for node in self.replicas}
        return [
            sum(missed(row, self.limit_ms) for row in window["requests"]) / len(window["requests"])
            for window in evidence["windows"]
        ]

    def _read_replica_log(self, node: str) -> dict[str, float]:
        result = self._docker(node, "tail", "-n", "4000", "/tmp/graynet-http-requests.jsonl")
        rows = [json.loads(line) for line in result.splitlines()]
        return {row["id"]: row["processing_ms"] for row in rows}

    def rows(self, phase: str) -> list[dict]:
        return [
            row
            for window in self.evidence["phases"][phase]["windows"]
            for row in window["requests"]
        ]

    def _affected(self, row: dict) -> bool:
        if self.kind == "spine_loss":
            return row["service"] == "api" and self.target in ingress_spines(row, self.spines)
        if self.kind == "slow_replica":
            return row["replica"] == self.target
        return False

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Check service impact and verify the predicted scope using captured traffic."""
        reasons = []
        spec = self.case.validation
        base_rows = self.rows("baseline")
        rows = self.rows(phase)
        for name in ("baseline", phase, *(("recovery",) if recovery is not None else ())):
            traffic = self.rows(name)
            if any(len(ingress_spines(row, self.spines)) != 1 for row in traffic):
                reasons.append(f"{name}:unobserved_or_ambiguous_forward_path")
            if set().union(*(ingress_spines(row, self.spines) for row in traffic)) != self.spines:
                reasons.append(f"{name}:incomplete_spine_coverage")
        for name, windows in (("baseline", baseline), ("recovery", recovery)):
            if windows is not None and any(value > spec.recovery_tolerance for value in windows):
                reasons.append(f"{name}:service_not_healthy")
        affected = [row for row in rows if self._affected(row)]
        unaffected = [row for row in rows if not self._affected(row)]
        if (
            not unaffected
            or sum(missed(row, self.limit_ms) for row in unaffected) / len(unaffected)
            > spec.recovery_tolerance
        ):
            reasons.append(f"{phase}:comparison_traffic_not_healthy")
        if self.kind != "none":
            qualifying = [value for value in incident if value >= spec.threshold]
            if len(qualifying) / len(incident) < spec.min_affected_fraction or not affected:
                reasons.append(f"{phase}:insufficient_service_impact")
            if (
                affected
                and sum(missed(row, self.limit_ms) for row in affected) / len(affected) < 0.8
            ):
                reasons.append(f"{phase}:insufficient_target_impact")
        if self.kind == "spine_loss":
            if len({(row["client_rack"], row["replica_rack"]) for row in affected}) < 2 or any(
                hit["device"] == self.target
                and hit["leg"] == "forward"
                and hit["direction"] == "Out"
                for row in affected
                for hit in row["path_observations"]
            ):
                reasons.append(f"{phase}:spine_drop_not_localized_to_multiple_rack_pairs")
            if not re.search(
                r"counter packets [1-9]\d*", self.evidence["phases"][phase]["injector_counter"]
            ):
                reasons.append(f"{phase}:spine_injector_recorded_no_drops")
        if self.kind == "slow_replica":
            logs = self.evidence["phases"][phase]["replica_logs"][self.target]
            processing = [logs[row["id"]] for row in affected if row["id"] in logs]
            if len(processing) < len(affected) / 2 or any(
                value < self.case.fault["delay_ms"] * 0.95 for value in processing
            ):
                reasons.append(f"{phase}:replica_processing_delay_unverified")
        med_base, med_incident = statistics.median(baseline), statistics.median(incident)
        med_recovery = statistics.median(recovery) if recovery is not None else None
        self.evidence["service_requirement_ms"] = self.limit_ms
        self.evidence["phases"][phase]["impact"] = {
            "expected_affected": len(affected),
            "comparison": len(unaffected),
            "baseline_p95_ms": percentile95([row["latency_ms"] for row in base_rows]),
            "incident_p95_ms": percentile95([row["latency_ms"] for row in rows]),
            "median_miss_fraction": med_incident,
            "service_violation": med_incident >= spec.threshold,
        }
        return ValidationReport(
            not reasons,
            tuple(reasons),
            med_base,
            med_incident,
            med_recovery,
            None,
            med_incident - med_base,
            sum(missed(row, self.limit_ms) for row in affected) / len(affected)
            if affected
            else None,
            abs(med_recovery - med_base) if med_recovery is not None else None,
        )

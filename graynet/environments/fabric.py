"""HTTP workloads and private case admission for a multi-rack fabric."""

import json
import math
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from ipaddress import IPv4Network
from typing import Any

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_capture import HTTP_HANDSHAKES, attach_paths, capture_packets
from graynet.environments.fabric_congestion import Congestion, queue_counters
from graynet.environments.fabric_edge import (
    BURST_FIXTURE,
    EDGE_KINDS,
    EDGE_SCOPE,
    FabricEdgeIncident,
)
from graynet.environments.fabric_edge import (
    NETWORK as EDGE_NETWORK,
)
from graynet.environments.fabric_multisite import NETWORK as MULTISITE_NETWORK
from graynet.environments.fabric_multisite import WORKERS, MultisiteIncident
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

HTTP = "/opt/graynet/http_workload.py"
FAULT_TABLE = "graynet_fault"
SERVICE_PORTS = {"api": 8080, "aux": 8081}
SLO_FLOOR_MS = 30
REQUEST_TIMEOUT = 0.45
PROBE_LOG_GRACE_SECONDS = 0.3
EDGE_REQUEST_SPACING = 0.044
MULTISITE_REQUEST_SPACING = 0.055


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


def expected_fabric_scope(fault: dict) -> tuple[str, ...] | None:
    """Return the traffic scope specified by a validated fabric fault."""
    kind, node = fault["kind"], fault.get("node")
    if kind == "spine_loss":
        return ("service:api", f"forward-via:{node}")
    if kind == "slow_replica":
        return (f"replica:{node}",)
    if kind == "prefix_loss":
        return (f"destination-prefix:{IPv4Network(fault['prefix'])}",)
    if kind == "shared_congestion":
        return (f"return-via:{node}:{fault['interface']}",)
    if kind in EDGE_SCOPE:
        return EDGE_SCOPE[kind]
    if kind != "none":
        raise ValueError(f"unknown fabric fault: {kind}")
    return None


class FabricBackend(ContainerlabBackend):
    """Deploy the fabric and verify HTTP impact independently of diagnosis."""

    tcp_nodelay = False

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
        self.links = [link["endpoints"] for link in self.network.topology["topology"]["links"]]
        self.prefix = None
        self.congestion = None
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
        self.edge = None
        self.multisite = None
        if case.network == MULTISITE_NETWORK:
            self.multisite = self._multisite_incident()
            valid = True
        elif self.kind == "spine_loss":
            valid = set(case.fault) == {"kind", "node"} and self.target in self.spines
        elif self.kind == "prefix_loss":
            if not isinstance(case.fault.get("prefix"), str):
                raise ValueError("prefix loss requires a destination prefix")
            self.prefix = IPv4Network(case.fault["prefix"])
            valid = (
                set(case.fault) == {"kind", "node", "prefix"}
                and self.target in self.racks
                and {
                    host.rack
                    for host in self.replicas.values()
                    if self.prefix.overlaps(IPv4Network(f"{host.address}/24", strict=False))
                }
                == {self.target}
                and all(
                    IPv4Network(f"{host.address}/24", strict=False) == self.prefix
                    for host in self.replicas.values()
                    if host.rack == self.target
                )
            )
        elif self.kind == "shared_congestion":
            self.congestion = Congestion.from_case(self)
            valid = True
        elif self.kind == "slow_replica":
            delay = case.fault.get("delay_ms")
            valid = (
                set(case.fault) == {"kind", "node", "delay_ms"}
                and self.target in self.replicas
                and self.replicas[self.target].role == "api"
                and type(delay) is int
                and REQUEST_TIMEOUT * 1000 < delay <= 2000
            )
        elif self.kind in EDGE_KINDS:
            valid = case.network == EDGE_NETWORK and set(case.fault) == {"kind"}
            if valid:
                self.edge = FabricEdgeIncident(self)
        else:
            valid = case.fault == {"kind": "none"}
        if not valid:
            raise ValueError("invalid HTTP fabric fault")
        self.namespaces: dict[str, str] = {}
        self.limit_ms: float | None = None
        self.sequence = 0
        self.active = False

    def _multisite_incident(self) -> MultisiteIncident:
        return MultisiteIncident(self)

    def deploy(self, case: CaseDefinition) -> None:
        if self.edge is None:
            self._deploy_lab(case)
        else:
            self._deploy_lab(case, extra_sources=(case.topology.parent / BURST_FIXTURE,))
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
            pool = ("--workers", str(WORKERS)) if self.multisite is not None else ()
            transport = ("--tcp-nodelay",) if self.tcp_nodelay else ()
            self._docker(
                node, "python3", HTTP, "serve", host.address, port, *pool, *transport, detached=True
            )
        for node, host in self.replicas.items():
            self._wait_http(node, host.address, SERVICE_PORTS[host.role])
        if self.edge is not None:
            self.edge.prepare()
        if self.multisite is not None:
            self.multisite.prepare()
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
            learned = [row for row in table if row.get("protocol") == "bgp"]
            installed = {row["dst"] for row in learned}
            if self.edge is None and self.multisite is None:
                installed = {
                    row["dst"]
                    for row in learned
                    if {hop.get("gateway") for hop in row.get("nexthops", [])}
                    == set(self.network.bgp_peers[node])
                }
            expected = {
                str(IPv4Network(f"{host.address}/24", strict=False))
                for host in self.hosts.values()
                if host.rack != node
            }
            if not expected <= installed:
                raise CommandError(
                    f"missing expected BGP routes on {node}: {sorted(expected - installed)}"
                )
        return {"bgp": bgp, "routes": routes}

    def _ns(self, node: str, *command: str) -> str:
        return run_process(
            ["nsenter", "-t", self.namespaces[node], "-n", *command], timeout=10
        ).stdout

    def _batch(self, client: str, *, replicas: tuple[str, ...], count: int) -> list[dict]:
        source = self.clients[client]
        requests = []
        for _ in range(count):
            for replica in replicas:
                destination = self.replicas[replica]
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
        pacing = ()
        if self.multisite is not None:
            # Stagger clients across sites and keep identical pacing between phases.
            offset = (
                MULTISITE_REQUEST_SPACING * sorted(self.clients).index(node) / len(self.clients)
            )
            pacing = ("--spacing", str(MULTISITE_REQUEST_SPACING), "--offset", str(offset))
        elif self.edge is not None:
            # Offset the second client at each site so the healthy workload
            # does not synchronize large responses on the same queue.
            offset = EDGE_REQUEST_SPACING / 2 if node in {"client2", "client4"} else 0
            pacing = ("--spacing", str(EDGE_REQUEST_SPACING), "--offset", str(offset))
        raw = self._docker(
            node,
            "python3",
            HTTP,
            "batch",
            json.dumps(batch),
            str(REQUEST_TIMEOUT),
            *pacing,
            timeout=20,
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
        count = 5 if self.multisite is not None else 8
        batches = {
            node: self._batch(node, replicas=tuple(self.replicas), count=count)
            for node in self.clients
        }
        started = time.time()
        bulk_before = self.edge.bulk_counters() if self.edge is not None else {}
        queues_before = self._queues()
        monitor = self.edge.sample_queues() if self.edge is not None else nullcontext({})
        with capture_packets(self.namespaces, HTTP_HANDSHAKES) as captures, monitor as samples:
            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                futures = [
                    pool.submit(self._request, node, batch) for node, batch in batches.items()
                ]
                rows = [row for future in futures for row in future.result()]
        attach_paths(rows, captures)
        queues_after = self._queues()
        bulk_after = self.edge.bulk_counters() if self.edge is not None else {}
        ended = time.time()
        return {
            "requests": rows,
            "captures": captures,
            "routing": self._routing(),
            **(
                {"workers": self.multisite.worker_snapshot(), "duration_seconds": ended - started}
                if self.multisite is not None
                else {}
            ),
            **(
                {
                    "queue_samples": samples,
                    "start_time": started,
                    "end_time": ended,
                    "bulk_bytes": {
                        link: count - bulk_before[link] for link, count in bulk_after.items()
                    },
                }
                if self.edge is not None
                else {}
            ),
            "queues": {
                link: {
                    field: value - queues_before[link][field]
                    for field, value in after.items()
                    if field not in {"backlog", "qlen"}
                }
                | {"backlog_bytes": after["backlog"], "backlog_packets": after["qlen"]}
                for link, after in queues_after.items()
                if link in queues_before
            },
        }

    def _queues(self) -> dict:
        return {
            f"{node}:{interface}": values
            for node in self.namespaces
            for interface, values in queue_counters(
                self._ns(node, "tc", "-j", "-s", "qdisc", "show"),
                self.network.policy.interfaces[node],
            ).items()
        }

    def inject(self, case: CaseDefinition) -> None:
        if self.multisite is not None:
            self.active = True
            self.multisite.inject()
            return
        if self.kind == "none":
            return
        if self.kind in ("spine_loss", "prefix_loss"):
            self._ns(self.target, "nft", "add", "table", "inet", FAULT_TABLE)
            self.active = True
            match = (
                ("tcp", "dport", str(SERVICE_PORTS["api"]))
                if self.kind == "spine_loss"
                else ("ip", "daddr", str(self.prefix))
            )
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
                *match,
                "counter",
                "drop",
            )
        elif self.kind == "slow_replica":
            self.active = True
            self._set_delay(case.fault["delay_ms"])
        elif self.congestion is not None:
            self.congestion.start(self)
        elif self.edge is not None:
            self.active = True
            self.edge.inject()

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
        if self.multisite is not None:
            self.multisite.recover(measure="incident" in self.evidence["phases"])
        elif self.kind in ("spine_loss", "prefix_loss"):
            self._ns(self.target, "nft", "delete", "table", "inet", FAULT_TABLE)
        elif self.kind == "slow_replica":
            self._set_delay(0)
        elif self.congestion is not None:
            self.congestion.stop(self)
        elif self.edge is not None:
            self.edge.recover()
        self.active = False

    def teardown(self, case: CaseDefinition) -> None:
        if self.owned:
            self._destroy_lab(case)

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        return self._measure_phase(phase)

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Record routing when the operator starts inspecting the incident samples."""
        self.evidence["investigation"] = {"routing_before": self._routing(), "probes": []}

    def finish_agent_window(self, case: CaseDefinition, baseline: tuple[float, ...]) -> None:
        """Check that routing and the active workload persist during diagnosis."""
        self.evidence["investigation"]["routing_after"] = self._routing()
        if self.congestion is not None and not self.congestion.running(self):
            raise CommandError("cross traffic ended during diagnosis")
        if self.edge is not None and not self.edge.stream_running():
            raise CommandError("bulk traffic ended during diagnosis")
        if self.multisite is not None:
            if not self.multisite.stream_running():
                raise CommandError("backbone transfer ended during diagnosis")
            samples = self._measure_phase("agent_window")
            return self.validate(baseline, samples, phase="agent_window")

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """Keep the congestion stream active through incident sampling and diagnosis."""
        if self.congestion is not None:
            self.congestion.duration_seconds += timeout_seconds

    def probe_http(self, client: str, replica: str, count: int) -> dict:
        """Measure fresh connections separately from the case admission samples."""
        investigation = self.evidence.get("investigation")
        if self.limit_ms is None or investigation is None or "routing_after" in investigation:
            raise ValueError("HTTP probes are available during diagnosis")
        batch = self._batch(client, replicas=(replica,), count=count)
        with capture_packets(self.namespaces, HTTP_HANDSHAKES) as captures:
            rows = self._request(client, batch)
        attach_paths(rows, captures)
        if any(row["status"] == "timeout" for row in rows):
            time.sleep(PROBE_LOG_GRACE_SECONDS)
        logs = self._read_replica_log(replica)
        investigation["probes"].append({"requests": rows, "captures": captures})
        return {
            "client": client,
            "replica": replica,
            "deadline_ms": self.limit_ms,
            "requests": [{**row, "processing_ms": logs.get(row["id"])} for row in rows],
        }

    def _measure_phase(self, phase: str) -> list[float]:
        evidence = self.evidence["phases"][phase] = {"windows": []}
        for _ in range(self.case.validation.min_samples):
            evidence["windows"].append(self._window())
        if phase == "baseline":
            good = [row["latency_ms"] for row in self.rows(phase) if row["status"] == "ok"]
            if not good:
                raise CommandError("no successful baseline requests")
            self.limit_ms = max(SLO_FLOOR_MS, 3 * percentile95(good))
        if self.active and self.kind in ("spine_loss", "prefix_loss"):
            evidence["injector_counter"] = self._ns(
                self.target, "nft", "list", "table", "inet", FAULT_TABLE
            )
        evidence["replica_logs"] = {node: self._read_replica_log(node) for node in self.replicas}
        fractions = [
            sum(missed(row, self.limit_ms) for row in window["requests"]) / len(window["requests"])
            for window in evidence["windows"]
        ]
        if self.edge is not None:
            evidence["selected_routes"] = self.edge.capture_routes()
            evidence["miss_fractions"] = fractions
        if self.multisite is not None:
            evidence["selected_routes"] = self.multisite.capture_routes()
            evidence["miss_fractions"] = fractions
        return fractions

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

    def expected_scope(self) -> tuple[str, ...] | None:
        """Return the private traffic scope for diagnosis scoring."""
        if self.multisite is not None:
            return None
        return expected_fabric_scope(self.case.fault)

    def _affected(self, row: dict) -> bool:
        if self.edge is not None:
            return self.edge.affected(row)
        if self.kind == "spine_loss":
            return row["service"] == "api" and self.target in ingress_spines(row, self.spines)
        if self.kind == "slow_replica":
            return row["replica"] == self.target
        if self.kind == "prefix_loss":
            return row["replica_rack"] == self.target
        if self.congestion is not None:
            return any(
                hit["device"] == self.congestion.node
                and hit["interface"] == self.congestion.interface
                and hit["leg"] == "return"
                and hit["direction"] == "Out"
                for hit in row["path_observations"]
            )
        return False

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Check service impact and verify the predicted scope using captured traffic."""
        if self.multisite is not None:
            return self.multisite.validate(baseline, incident, recovery, phase=phase)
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
        healthy_phases = [("baseline", baseline), ("recovery", recovery)]
        if self.kind == "none":
            healthy_phases.append((phase, incident))
        for name, windows in healthy_phases:
            if windows is None:
                continue
            limit = (
                statistics.median(windows)
                if self.edge is not None and name == "recovery"
                else max(windows)
            )
            if limit > spec.recovery_tolerance:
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
            minimum_impact = (
                spec.threshold if self.edge is not None else 0.55 if self.congestion else 0.8
            )
            if (
                affected
                and sum(missed(row, self.limit_ms) for row in affected) / len(affected)
                < minimum_impact
            ):
                reasons.append(f"{phase}:insufficient_target_impact")
        if self.edge is not None:
            reasons.extend(
                self.edge.validate(self.evidence["phases"][phase], recovered=recovery is not None)
            )
        if self.kind in ("spine_loss", "prefix_loss"):
            if len({(row["client_rack"], row["replica_rack"]) for row in affected}) < 2 or any(
                {
                    hit["direction"]
                    for hit in row["path_observations"]
                    if hit["device"] == self.target and hit["leg"] == "forward"
                }
                != {"In"}
                for row in affected
            ):
                reasons.append(f"{phase}:forwarding_drop_not_localized_to_multiple_rack_pairs")
            if not re.search(
                r"counter packets [1-9]\d*", self.evidence["phases"][phase]["injector_counter"]
            ):
                reasons.append(f"{phase}:forwarding_injector_recorded_no_drops")
        if self.congestion is not None:
            link = f"{self.congestion.node}:{self.congestion.interface}"
            windows = self.evidence["phases"][phase]["windows"]
            if any(
                window["queues"].get(link, {}).get("drops", 0) == 0
                or window["queues"].get(link, {}).get("overlimits", 0) == 0
                for window in windows
            ):
                reasons.append(f"{phase}:competing_traffic_did_not_fill_the_queue")
            if {row["service"] for row in affected if missed(row, self.limit_ms)} != {
                "api",
                "catalog",
            }:
                reasons.append(f"{phase}:shared_impact_not_observed")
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

"""Measure persistent HTTP connections on two equal cost paths per site."""

import json
import re
import statistics
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_congestion import queue_counters
from graynet.environments.fabric_multisite import NETWORK, SITES
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

POOL_PROFILE = "connection_pool"
POOL_FAULT = "pool_imbalance"
PROGRAM = "/opt/graynet/pool_workload.py"
PORT = 8090
NORMAL_MBPS = 16
TRIGGER_MBPS = 3
CONNECTIONS_PER_PATH = 12
CANDIDATE_CONNECTIONS = 48
WINDOWS_PER_PROCESS = 500
DEADLINE_MS = 180
MIN_PATH_SHARE = 0.85
PACKET = re.compile(r"^(\d+\.\d+)\s+(eth\d+)\s+Out\s+IP\s+[\d.]+\.8090 > [\d.]+\.(\d+):")


@dataclass(frozen=True)
class PoolSite:
    """The workload endpoints and response egress ports in one site."""

    name: str
    client: str
    server: str
    leaf: str
    links: dict[str, str]


def is_pool_case(case: CaseDefinition) -> bool:
    """Identify the pooled workload independently of fault selection."""
    return case.workload.get("profile") == POOL_PROFILE


def packets_by_port(captures: dict, interfaces: dict[str, str]) -> dict[int, dict[str, list]]:
    """Index response packets by TCP port and the observed egress link."""
    result: dict[int, dict[str, list]] = {}
    for node, interface in interfaces.items():
        for row in captures[node]:
            packet = PACKET.match(row)
            if packet and packet[2] == interface:
                port = int(packet[3])
                result.setdefault(port, {}).setdefault(f"{node}:{interface}", []).append(
                    float(packet[1])
                )
    return result


def _wait(check: Callable[[], Any], label: str) -> Any:
    deadline = time.monotonic() + 36
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.14)
    raise CommandError(f"pool workload did not reach {label}")


def _p95(samples: list[float]) -> float:
    return round(statistics.quantiles(samples, n=20, method="inclusive")[-1], 2)


class PoolFabricBackend(ContainerlabBackend):
    """Keep the incident connection pool active through diagnosis and recovery."""

    def __init__(self, case: CaseDefinition) -> None:
        self._initialize_lab(case)
        assert self.network.hosts is not None
        self.hosts = self.network.hosts
        self.sites = {
            name: PoolSite(
                name,
                f"{name}-client1",
                f"{name}-catalog",
                f"{name}-l2",
                {f"{name}-s1": "eth1", f"{name}-s2": "eth1"},
            )
            for name in SITES
        }
        workload = case.workload
        self.site = self.sites.get(workload.get("site"))
        self.mode = workload.get("trial")
        self.seed = workload.get("seed")
        self.spine = workload.get("spine")
        if (
            case.network != NETWORK
            or self.site is None
            or self.mode not in ("steady", "random", "recent")
            or type(self.seed) is not int
            or not 0 <= self.seed <= 50
            or type(self.spine) is not int
            or self.spine not in (1, 2)
            or case.fault != {"kind": POOL_FAULT if self.mode == "recent" else "none"}
            or case.validation.metric != "request_miss_fraction"
            or not 3 <= case.validation.min_samples <= 5
        ):
            raise ValueError("invalid connection pool case")
        self.trigger = f"{self.site.name}-s{self.spine}"
        self.namespaces: dict[str, str] = {}
        self.first_ports: dict[str, int] = {}
        self.sessions: dict[str, dict[int, str]] = {}
        self.epoch = ""
        self.capture_filter = f"ip and tcp src port {PORT} and tcp[13] & 10 != 0"

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """The workload already covers the maximum supported agent deadline."""

    def _ns(self, node: str, *command: str) -> str:
        return run_process(["nsenter", "-t", self.namespaces[node], "-n", *command]).stdout

    def deploy(self, case: CaseDefinition) -> None:
        """Bring up the shared fabric and install an equal rate on both paths."""
        self._deploy_lab(case)
        self._wait_for_routing()
        self.evidence["seed"] = self.seed
        for site in self.sites.values():
            for node in (*site.links, site.leaf):
                self.namespaces[node] = run_process(
                    ["docker", "inspect", "--format", "{{.State.Pid}}", self._container(node)]
                ).stdout.strip()
            self._ns(site.leaf, "sysctl", "-w", "net.ipv4.fib_multipath_hash_fields=55")
            self._ns(site.leaf, "sysctl", "-w", "net.ipv4.fib_multipath_hash_policy=3")
            for node in site.links:
                self._shape(node, site.links[node], NORMAL_MBPS, "replace")
            self._docker(
                site.server,
                "python3",
                PROGRAM,
                "serve",
                self.hosts[site.server].address,
                str(PORT),
                detached=True,
            )
        for site in self.sites.values():
            _wait(
                lambda site=site: f":{PORT}" in self._docker(site.server, "ss", "-H", "-lnt"),
                f"service on {site.server}",
            )

    def _shape(self, node: str, interface: str, rate: int, action: str) -> None:
        self._ns(
            node,
            "tc",
            "qdisc",
            action,
            "dev",
            interface,
            "root",
            "tbf",
            "rate",
            f"{rate}mbit",
            "burst",
            "8kb",
            "limit",
            "512kb",
        )

    def _queue_state(self) -> dict:
        output = {}
        for site in self.sites.values():
            for node, interface in site.links.items():
                raw = json.loads(self._ns(node, "tc", "-j", "-d", "-s", "qdisc", "show"))
                entry = next(row for row in raw if row["dev"] == interface and row["root"])
                output[f"{node}:{interface}"] = {
                    **queue_counters(json.dumps(raw), [interface])[interface],
                    "capacity_mbps": entry["options"]["rate"] * 8 / 1e6,
                }
        return output

    def _routes(self) -> dict:
        return {
            site.name: json.loads(
                self._ns(site.leaf, "ip", "-j", "route", "show", "protocol", "bgp")
            )
            for site in self.sites.values()
        }

    def _capture_nodes(self) -> dict[str, str]:
        return {node: self.namespaces[node] for site in self.sites.values() for node in site.links}

    def _file(self, site: PoolSite, name: str) -> str:
        return f"/tmp/graynet-pool-{self.epoch}/{name}"

    def _exists(self, site: PoolSite, name: str) -> bool:
        return bool(
            self._docker(
                site.client,
                "sh",
                "-c",
                'test ! -f "$1" || echo ready',
                "wait",
                self._file(site, name),
            ).strip()
        )

    def _signal(self, name: str) -> None:
        for site in self.sites.values():
            self._docker(site.client, "touch", self._file(site, name))

    def _prepare_epoch(self, epoch: str) -> None:
        self.epoch = epoch
        with capture_packets(self._capture_nodes(), self.capture_filter) as captures:
            for index, site in enumerate(self.sites.values()):
                port = 23000 + self.seed * 300 + index * 90 + (50 if epoch == "incident" else 0)
                self.first_ports[site.name] = port
                policy = (
                    "random"
                    if epoch == "incident" and site == self.site and self.mode == "random"
                    else "mru"
                )
                self._docker(
                    site.client,
                    "sh",
                    "-c",
                    'exec python3 "$@" > "$5.log" 2>&1',
                    "pool",
                    PROGRAM,
                    "exercise",
                    self.hosts[site.client].address,
                    self.hosts[site.server].address,
                    str(PORT),
                    self._file(site, "").rstrip("/"),
                    "--policy",
                    policy,
                    "--first-port",
                    str(port),
                    "--connections",
                    str(CANDIDATE_CONNECTIONS),
                    "--windows",
                    str(WINDOWS_PER_PROCESS),
                    "--seed",
                    str(self.seed + index),
                    detached=True,
                )
            for site in self.sites.values():
                _wait(
                    lambda site=site: self._exists(site, "ready"), f"connections on {site.client}"
                )

        records = {}
        for site in self.sites.values():
            self.sessions[site.name] = self._balanced_connections(site, captures)
            records[site.name] = self.sessions[site.name]
        self.evidence[f"{epoch}_connections"] = {"links": records, "captures": captures}

        rate_changed = epoch == "incident" and self.mode != "steady"
        interface = self.site.links[self.trigger]
        if rate_changed:
            self._shape(self.trigger, interface, TRIGGER_MBPS, "change")
        try:
            before = self._queue_state()
            for site in self.sites.values():
                self._docker(
                    site.client,
                    "sh",
                    "-c",
                    'echo "$1" > "$2.tmp" && mv "$2.tmp" "$2"',
                    "select",
                    json.dumps(list(self.sessions[site.name])),
                    self._file(site, "selected.json"),
                )
            warmup = {}
            for site in self.sites.values():
                _wait(
                    lambda site=site: self._exists(site, "warmup.json"), f"warmup on {site.client}"
                )
                warmup[site.name] = json.loads(
                    self._docker(site.client, "cat", self._file(site, "warmup.json"))
                )
            after = self._queue_state()
        finally:
            if rate_changed:
                self._shape(self.trigger, interface, NORMAL_MBPS, "change")
        self.evidence[f"{epoch}_warmup"] = {
            "queries": warmup,
            "queues_before": before,
            "queues_after": after,
            "routes": self._routes(),
        }

    def _balanced_connections(self, site: PoolSite, captures: dict) -> dict[int, str]:
        packets = packets_by_port(captures, site.links)
        selected = {}
        for node, interface in site.links.items():
            link = f"{node}:{interface}"
            ports = sorted(port for port, paths in packets.items() if set(paths) == {link})
            if len(ports) < CONNECTIONS_PER_PATH:
                raise CommandError(f"insufficient connections observed on {link}")
            selected.update(dict.fromkeys(ports[:CONNECTIONS_PER_PATH], link))
        return selected

    def inject(self, case: CaseDefinition) -> None:
        """Stop the reference run and stage the incident with the same query schedule."""
        self._signal("stop")
        for site in self.sites.values():
            _wait(lambda site=site: self._exists(site, "done"), f"baseline stop on {site.client}")
        self._prepare_epoch("incident")

    def _windows(self, site: PoolSite, start: float) -> list[dict]:
        path = self._file(site, "windows.jsonl")
        raw = self._docker(
            site.client, "sh", "-c", 'test ! -f "$1" || tail -n 8 "$1"', "read", path
        )
        windows = [
            json.loads(line) for line in raw.splitlines(keepends=True) if line.endswith("\n")
        ]
        return [window for window in windows if window["waves"][0]["scheduled"] >= start]

    def _sample(self, phase: str, signal: str | None = None) -> list[float]:
        count = self.case.validation.min_samples
        with capture_packets(self._capture_nodes(), self.capture_filter) as captures:
            start = time.time()
            before = self._queue_state()
            if signal is not None:
                self._signal(signal)
            batches = {
                site.name: _wait(
                    lambda site=site: (
                        windows if len(windows := self._windows(site, start)) >= count else None
                    ),
                    f"query windows on {site.client}",
                )[:count]
                for site in self.sites.values()
            }
            after = self._queue_state()
        observations = self._observations(batches, captures)
        fractions = []
        for windows in zip(*observations.values(), strict=True):
            fractions.append(
                sum(w["misses"] for w in windows) / sum(w["requests"] for w in windows)
            )
        self.evidence["phases"][phase] = {
            "capture_started": start,
            "captures": captures,
            "samples": observations,
            "queues_before": before,
            "queues_after": after,
            "routes": self._routes(),
            "impact": {
                "service_violation": all(f >= self.case.validation.threshold for f in fractions)
            },
        }
        return fractions

    def _observations(self, batches: dict, captures: dict) -> dict:
        observations = {}
        for name, windows in batches.items():
            wire = packets_by_port(captures, self.sites[name].links)
            data = []
            for window in windows:
                waves = window["waves"]
                counts: Counter[str] = Counter()
                latencies = []
                for wave in waves:
                    for row in wave["queries"]:
                        port = row["port"]
                        link = self.sessions[name][port]
                        row["observed_paths"] = [
                            path
                            for path, stamps in wire.get(port, {}).items()
                            if any(row["started"] <= stamp <= row["ended"] for stamp in stamps)
                        ]
                        if row["observed_paths"] == [link]:
                            counts[link] += 1
                        latencies.append((row["ended"] - wave["scheduled"]) * 1000)
                data.append(
                    {
                        "requests": len(latencies),
                        "misses": sum(ms > DEADLINE_MS for ms in latencies),
                        "p95_ms": _p95(latencies),
                        "paths": dict(counts),
                        "waves": waves,
                    }
                )
            observations[name] = data
        return observations

    def measure(self, case: CaseDefinition, phase: Phase) -> Sequence[float]:
        """Record a fixed number of comparable windows on all three sites."""
        if phase == "baseline":
            self._prepare_epoch("baseline")
        return self._sample(phase, signal="start" if phase in ("baseline", "incident") else None)

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Record when diagnosis starts without interrupting the live pools."""
        self.evidence["investigation_started"] = time.time()

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Check that the same live pools still exhibit the measured behavior."""
        samples = self._sample("agent_window")
        return self.validate(baseline, samples, phase="agent_window")

    def recover(self, case: CaseDefinition) -> None:
        """Change the selection order without replacing the active TCP connections."""
        if self.epoch == "incident" and "incident" in self.evidence["phases"]:
            self._signal("recovery")
            self._wait_for_recovery()

    def _wait_for_recovery(self) -> None:
        # A window already underway uses the previous policy. Let it finish
        # before taking the recovery capture.
        for site in self.sites.values():
            start = time.time()
            _wait(
                lambda site=site, start=start: self._windows(site, start),
                f"recovery on {site.client}",
            )

    def teardown(self, case: CaseDefinition) -> None:
        """Remove the owned containers and any persistent connections."""
        if self.owned:
            logs = {}
            for site in self.sites.values():
                for phase in ("baseline", "incident"):
                    try:
                        logs[f"{site.name}:{phase}"] = self._docker(
                            site.client, "tail", "-n", "50", f"/tmp/graynet-pool-{phase}.log"
                        )
                    except CommandError:
                        continue  # A failed deploy may not have started this worker.
            self.evidence["workload_logs"] = logs
            self._destroy_lab(case)

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Require service impact, correct scope, observed paths and restored link capacity."""
        reasons = []
        spec = self.case.validation
        active = self.mode == "recent"
        target_link = f"{self.trigger}:{self.site.links[self.trigger]}"
        phases = [("baseline", baseline, False), (phase, incident, active)]
        if recovery is not None:
            phases.append(("recovery", recovery, False))
        phases_data = self.evidence["phases"]
        for name, fractions, degraded in phases:
            record = phases_data[name]
            for side in ("queues_before", "queues_after"):
                if any(q["capacity_mbps"] != NORMAL_MBPS for q in record[side].values()):
                    reasons.append(f"{name}:capacity_not_restored")
            if record["routes"] != phases_data["baseline"]["routes"]:
                reasons.append(f"{name}:forwarding_changed")
            for site, windows in record["samples"].items():
                expected = degraded and site == self.site.name
                for window in windows:
                    total = window["requests"]
                    observed = sum(window["paths"].values())
                    if observed < MIN_PATH_SHARE * total:
                        reasons.append(f"{name}:{site}:missing_wire_observations")
                    rate = window["misses"] / total
                    if expected:
                        if (
                            rate < 0.30
                            or window["paths"].get(target_link, 0) < MIN_PATH_SHARE * total
                        ):
                            reasons.append(f"{name}:{site}:imbalance_not_sustained")
                    elif rate > spec.recovery_tolerance:
                        reasons.append(f"{name}:{site}:unexpected_latency")
            if any((value >= spec.threshold) != degraded for value in fractions):
                reasons.append(f"{name}:unexpected_service_state")
        if self.mode != "steady":
            history = self.evidence["incident_warmup"]
            if history["queues_before"][target_link]["capacity_mbps"] != TRIGGER_MBPS:
                reasons.append("trigger_not_measured")
            slow = [
                (row["ended"] - row["started"]) * 1000
                for row in history["queries"][self.site.name]
                if self.sessions[self.site.name][row["port"]] == target_link
            ]
            if phase == "incident" and _p95(slow) < 400:
                reasons.append("trigger_did_not_delay_connections")
        base, during = statistics.median(baseline), statistics.median(incident)
        after = statistics.median(recovery) if recovery else None
        return ValidationReport(
            not reasons,
            tuple(dict.fromkeys(reasons)),
            base,
            during,
            after,
            None,
            during - base,
            None,
            abs(after - base) if after is not None else None,
        )

"""Verify capacity loss caused by failed checks of functioning service replicas."""

import csv
import io
import json
import shutil
import statistics
import tempfile
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from graynet.environments.base import Phase
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_multisite import SITES, MultisiteIncident
from graynet.environments.fabric_programming import ProgrammingBackend
from graynet.evaluation.validation import ValidationReport
from graynet.paths import REPOSITORY_ROOT
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

PROFILE = "health_feedback"
FAULT = "health_check_forwarding_gap"
SOURCE = REPOSITORY_ROOT / "environments/multisite_health/workload.py"
IMAGE = "haproxy:3.0-alpine@sha256:1c15903c50d5510dcc01de755049e7015a6dd3f35bb2dc4582e888116cb71d8f"
SERVICE_PORT = 8095
FRONT_PORT = 8096
ADMIN_PORT = 8097
REQUESTS_PER_CLIENT = 8
DEADLINE_MS = 800
WORK_SECONDS = 0.12
MAX_DIRECT_MS = 400


def is_health_case(case: CaseDefinition) -> bool:
    """Identify cases with a separate service health supervisor."""
    return case.workload.get("profile") == PROFILE


def request_missed(row: dict, deadline_ms: float = DEADLINE_MS) -> bool:
    """Apply the workload's latency and response requirement."""
    return row["status"] != 200 or row["latency_ms"] > deadline_ms


class HealthFeedbackBackend(ProgrammingBackend):
    """Run a load balancer and independent checks across the shared fabric."""

    deadline_ms = DEADLINE_MS
    work_seconds = WORK_SECONDS
    wave_lead_seconds = 1.0
    supervisor_mode = "supervise"
    capture_filter = f"ip and tcp port {SERVICE_PORT} and tcp[13] & 2 != 0"

    def __init__(self, case: CaseDefinition) -> None:
        super().__init__(case)
        self.limit_ms = self.deadline_ms
        self.monitor = self.client_node
        self.proxy = f"{self.source_site}-client2"
        self.measured_clients = tuple(f"{site}-client1" for site in SITES)
        self.capacities = {
            f"{site}-catalog": 4 if site == self.target_site else 1 for site in SITES
        }
        self.affected = self.kind == FAULT
        self.blockers = (f"{self.source_site}-s1", f"{self.source_site}-s2")
        self.collectors = (self.hosts[self.monitor].rack, *self.blockers, self.new_service.origin)
        self.code = SOURCE.read_text(encoding="utf-8")
        self.helper = f"{self._container(self.proxy)}-balancer"
        self.helper_started = False
        self.runtime_directory: Path | None = None
        self.fault_active = False

    def _multisite_incident(self) -> MultisiteIncident:
        return MultisiteIncident(self, allowed_faults=frozenset({"none", FAULT}))

    def _call(self, node: str, mode: str, *arguments: object, detached: bool = False) -> str:
        return self._docker(
            node,
            "python3",
            "-c",
            self.code,
            mode,
            *(str(value) for value in arguments),
            detached=detached,
            timeout=15,
        )

    def _admin(self, text: str) -> str:
        return self._call(self.monitor, "command", self.hosts[self.proxy].address, ADMIN_PORT, text)

    def _stats(self) -> list[dict]:
        raw = self._admin("show stat").lstrip("# ")
        return [row for row in csv.DictReader(io.StringIO(raw)) if row.get("pxname") == "service"]

    def _wait_membership(self, *, excluded: bool) -> None:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            rows = self._stats()
            current = next((row for row in rows if row["svname"] == self.service), {})
            if current and (current["status"] == "MAINT") == excluded:
                return
            time.sleep(0.2)
        raise CommandError(f"health supervisor did not set expected membership: {rows}")

    def _mode(self, *, enforce: bool) -> None:
        value = "enforce" if enforce else "observe"
        self._docker(
            self.monitor,
            "sh",
            "-ec",
            'echo "$1" > /tmp/check-mode.tmp && mv /tmp/check-mode.tmp /tmp/check-mode',
            "mode",
            value,
        )

    def _start_services(self) -> None:
        for node, workers in self.capacities.items():
            self._call(node, "serve", node, SERVICE_PORT, workers, self.work_seconds, detached=True)

    def _supervisor_configuration(self) -> dict:
        return {
            "admin": self.hosts[self.proxy].address,
            "admin_port": ADMIN_PORT,
            "port": SERVICE_PORT,
            "checks": {
                node: self.new_service.address if node == self.service else self.hosts[node].address
                for node in self.capacities
            },
        }

    def _configuration(self) -> str:
        proxy = self.hosts[self.proxy].address
        lines = [
            "global",
            "  log stdout format raw local0",
            "  maxconn 256",
            f"  stats socket ipv4@{proxy}:{ADMIN_PORT} level admin",
            "defaults",
            "  mode http",
            "  log global",
            "  option httplog",
            "  timeout connect 1s",
            "  timeout client 4s",
            "  timeout server 4s",
            "  timeout queue 4s",
            "frontend ingress",
            f"  bind {proxy}:{FRONT_PORT}",
            "  default_backend service",
            "backend service",
            "  balance leastconn",
        ]
        lines.extend(
            f"  server {node} {self.hosts[node].address}:{SERVICE_PORT} weight {workers} maxconn {workers}"
            for node, workers in self.capacities.items()
        )
        return "\n".join(lines) + "\n"

    def deploy(self, case: CaseDefinition) -> None:
        """Start identical serving capacity, routing, and checks in every variant."""
        self._deploy_lab(case, extra_sources=(SOURCE,))
        self._wait_for_routing()
        for node in sorted(self.network.policy.routers):
            self.namespaces[node] = run_process(
                ["docker", "inspect", "--format", "{{.State.Pid}}", self._container(node)],
                timeout=5,
            ).stdout.strip()
        endpoint = self.new_service
        self._docker(endpoint.node, "ip", "addr", "add", endpoint.prefix, "dev", "lo")
        self._ns(endpoint.origin, "ip", "route", "replace", endpoint.prefix, "via", endpoint.legacy)
        for node in self.namespaces:
            self._ns(node, "ip", "route", "replace", "blackhole", "10.91.0.0/16")
        self._announce(endpoint, active=True)
        self._converge(endpoint, announced=True)
        self._start_services()
        self.runtime_directory = Path(tempfile.mkdtemp(prefix="graynet-health-"))
        config = self.runtime_directory / "haproxy.cfg"
        config.write_text(self._configuration(), encoding="utf-8")
        self.evidence["load_balancer_configuration"] = config.read_text(encoding="utf-8")
        self.evidence["images"][IMAGE] = json.loads(
            run_process(["docker", "image", "inspect", IMAGE], timeout=15).stdout
        )[0]["Id"]
        self.helper_started = True
        run_process(
            [
                "docker",
                "run",
                "-d",
                "--user",
                "0",
                "--name",
                self.helper,
                "--network",
                f"container:{self._container(self.proxy)}",
                "--mount",
                f"type=bind,src={config},dst=/usr/local/etc/haproxy/haproxy.cfg,readonly",
                IMAGE,
            ],
            timeout=25,
        )
        time.sleep(1)
        self._mode(enforce=True)
        configuration = self._supervisor_configuration()
        self.evidence["health_configuration"] = {"source": self.monitor, **configuration}
        self._call(
            self.monitor,
            self.supervisor_mode,
            json.dumps(configuration),
            detached=True,
        )
        time.sleep(2)
        self._wait_membership(excluded=False)

    def inject(self, case: CaseDefinition) -> None:
        """Readmit the check address while its source site's forwarding updates stall."""
        if not self.affected:
            return
        endpoint = self.new_service
        self._announce(endpoint, active=False)
        self._converge(endpoint, announced=False)
        for node in self.blockers:
            self._stop(node)
        self._announce(endpoint, active=True)
        self._converge(endpoint, announced=True, absent_at=self.blockers)
        self._wait_membership(excluded=True)
        self.fault_active = True

    def _routing_history(self) -> dict:
        return {
            node: {
                "routes": {self.new_service.prefix: self._routes(node, self.new_service)},
                "peer_states": {
                    peer: row["state"]
                    for peer, row in self._bgp(node, "show bgp ipv4 unicast summary json")[
                        "peers"
                    ].items()
                },
            }
            for node in self.monitors
        }

    def _direct(self) -> list[dict]:
        def probes(client: str) -> list[dict]:
            rows = []
            for node in self.capacities:
                address = self.hosts[node].address
                rows.append(
                    {
                        "client": client,
                        "replica": node,
                        "destination": address,
                        "path": "/work",
                        **json.loads(self._call(client, "request", address, SERVICE_PORT, "/work")),
                    }
                )
            rows.append(
                {
                    "client": client,
                    "replica": self.service,
                    "destination": self.new_service.address,
                    "path": "/health",
                    **json.loads(
                        self._call(
                            client,
                            "request",
                            self.new_service.address,
                            SERVICE_PORT,
                            "/health",
                            0.25,
                        )
                    ),
                }
            )
            return rows

        with ThreadPoolExecutor(max_workers=3) as pool:
            return [row for rows in pool.map(probes, self.measured_clients) for row in rows]

    def _window(self) -> dict:
        start = time.time() + self.wave_lead_seconds
        samples = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = {
                node: pool.submit(
                    self._call,
                    node,
                    "wave",
                    self.hosts[self.proxy].address,
                    FRONT_PORT,
                    REQUESTS_PER_CLIENT,
                    start,
                )
                for node in self.measured_clients
            }
            while any(not job.done() for job in jobs.values()):
                samples.append({"time": time.time(), "rows": self._stats()})
                time.sleep(0.06)
            rows = [
                {
                    "client": node,
                    "replica": row.get("body"),
                    "id": f"req-{start:.6f}-{node}-{row['index']}",
                    **row,
                }
                for node, job in jobs.items()
                for row in json.loads(job.result())
            ]
        return {"requests": rows, "queues": samples}

    def _measure(self, phase: str) -> list[float]:
        started = time.time()
        routing = self._routing_history()
        with capture_packets(
            {node: self.namespaces[node] for node in self.collectors},
            self.capture_filter,
        ) as captures:
            windows = [self._window() for _ in range(self.case.validation.min_samples)]
            direct = self._direct()
        checks = [
            row
            for line in self._docker(self.monitor, "cat", "/tmp/health-checks.jsonl").splitlines()
            if (row := json.loads(line))["time"] >= started
        ]
        fractions = [
            sum(request_missed(row, self.deadline_ms) for row in w["requests"]) / len(w["requests"])
            for w in windows
        ]
        self.evidence["phases"][phase] = {
            "started": started,
            "ended": time.time(),
            "windows": windows,
            "routing": routing,
            "routing_after": self._routing_history(),
            "direct": direct,
            "checks": checks,
            "captures": captures,
            "impact": {
                "service_violation": all(
                    value >= self.case.validation.threshold for value in fractions
                )
            },
        }
        return fractions

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        """Measure service impact and the checking path during the same interval."""
        return self._measure(phase)

    def recover(self, case: CaseDefinition) -> None:
        """Restore capacity separately from restoring the failed checking route."""
        if not self.fault_active:
            return
        self._mode(enforce=False)
        self._wait_membership(excluded=False)
        self._measure("capacity_restored")
        self._mode(enforce=True)
        self._wait_membership(excluded=True)
        self._measure("reexcluded")
        for node in tuple(self.paused):
            self._resume(node)
        self._converge(self.new_service, announced=True)
        self._wait_membership(excluded=False)
        self.fault_active = False

    def _check_routing(self, name: str, *, gap: bool) -> set[str]:
        data = self.evidence["phases"][name]
        reasons = set()
        for snapshot in (data["routing"], data["routing_after"]):
            for node, state in snapshot.items():
                route = state["routes"][self.new_service.prefix]
                if any(value != "Established" for value in state["peer_states"].values()):
                    reasons.add(f"{name}:{node}:bgp_not_established")
                if not any(row["selected"] for row in route["bgp"]) or bool(route["kernel"]) == (
                    gap and node in self.blockers
                ):
                    reasons.add(f"{name}:{node}:unexpected_forwarding")
        return reasons

    def _check_direct(self, name: str, *, gap: bool) -> set[str]:
        data = self.evidence["phases"][name]
        reasons = set()
        for client in self.measured_clients:
            direct = [row for row in data["direct"] if row["client"] == client]
            if len(direct) != len(self.capacities) + 1:
                reasons.add(f"{name}:{client}:missing_direct_checks")
            for row in direct:
                check_failure = gap and client == self.monitor and row["path"] == "/health"
                if check_failure != (row["status"] != 200):
                    reasons.add(f"{name}:{client}:unexpected_direct_result")
                if not check_failure and (
                    row.get("body") != row["replica"] or row["latency_ms"] > MAX_DIRECT_MS
                ):
                    reasons.add(f"{name}:{client}:direct_service_degraded")
        return reasons

    def _check_phase(self, name: str, *, gap: bool, excluded: bool) -> set[str]:
        data = self.evidence["phases"][name]
        reasons = self._check_routing(name, gap=gap) | self._check_direct(name, gap=gap)
        for node in self.capacities:
            checks = [row for row in data["checks"] if row["node"] == node]
            if len(checks) < 3 or any(
                (row["result"]["status"] != 200) != (gap and node == self.service)
                or row["excluded"] != (excluded and node == self.service)
                for row in checks
            ):
                reasons.add(f"{name}:{node}:unexpected_check_results")
        if gap and not any(
            f"{self.hosts[self.monitor].address}." in line
            and f"> {self.new_service.address}.{SERVICE_PORT}:" in line
            and " In " in line
            for node in self.blockers
            for line in data["captures"][node]
        ):
            reasons.add(f"{name}:missing_check_path_packets")
        for window in data["windows"]:
            rows = window["requests"]
            if len(rows) != len(self.measured_clients) * REQUESTS_PER_CLIENT or any(
                row["status"] != 200 for row in rows
            ):
                reasons.add(f"{name}:incomplete_workload")
            if any(row.get("body") not in self.capacities for row in rows):
                reasons.add(f"{name}:unexpected_replica")
            fraction = sum(request_missed(row, self.deadline_ms) for row in rows) / len(rows)
            if (fraction >= self.case.validation.threshold) != excluded or (
                not excluded and fraction
            ):
                reasons.add(f"{name}:unexpected_service_impact")
            assigned = sum(row["replica"] == self.service for row in rows)
            if (assigned == 0) != excluded:
                reasons.add(f"{name}:unexpected_capacity_use")
            if not window["queues"]:
                reasons.add(f"{name}:missing_queue_samples")
            if excluded and not any(
                int(row["qcur"] or 0) > 0 for sample in window["queues"] for row in sample["rows"]
            ):
                reasons.add(f"{name}:missing_queue_buildup")
            for sample in window["queues"]:
                members = {
                    row["svname"]: row for row in sample["rows"] if row["svname"] in self.capacities
                }
                if set(members) != set(self.capacities) or any(
                    (row["status"] == "MAINT") != (excluded and node == self.service)
                    for node, row in members.items()
                ):
                    reasons.add(f"{name}:unexpected_membership")
        return reasons

    def validate(
        self,
        baseline: Sequence[float],
        incident: Sequence[float],
        recovery: Sequence[float] | None = None,
        *,
        phase: str = "incident",
    ) -> ValidationReport:
        """Require measured impact, working direct service, and independent recovery."""
        reasons = self._check_phase("baseline", gap=False, excluded=False)
        reasons |= self._check_phase(phase, gap=self.affected, excluded=self.affected)
        if recovery is not None:
            reasons |= self._check_phase("recovery", gap=False, excluded=False)
            if self.affected:
                reasons |= self._check_phase("capacity_restored", gap=True, excluded=False)
                reasons |= self._check_phase("reexcluded", gap=True, excluded=True)
        before, during = statistics.median(baseline), statistics.median(incident)
        after = statistics.median(recovery) if recovery is not None else None
        return ValidationReport(
            not reasons,
            tuple(sorted(reasons)),
            before,
            during,
            after,
            None,
            during - before,
            None,
            abs(after - before) if after is not None else None,
        )

    def teardown(self, case: CaseDefinition) -> None:
        """Remove the helper and resume routing before destroying the owned lab."""
        try:
            if self.helper_started:
                run_process(["docker", "stop", "-t", "2", self.helper], timeout=15, check=False)
                run_process(["docker", "rm", self.helper], timeout=15, check=False)
            for node in tuple(self.paused):
                self._resume(node)
        finally:
            try:
                super().teardown(case)
            finally:
                if self.runtime_directory is not None:
                    shutil.rmtree(self.runtime_directory)

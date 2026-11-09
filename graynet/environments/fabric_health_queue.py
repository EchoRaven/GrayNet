"""Measure service degradation caused by delayed checks of healthy replicas."""

import json
import time

from graynet.environments.fabric_health import (
    ADMIN_PORT,
    REQUESTS_PER_CLIENT,
    SERVICE_PORT,
    HealthFeedbackBackend,
    request_missed,
)
from graynet.environments.fabric_multisite import MultisiteIncident
from graynet.runtime.commands import CommandError
from graynet.scenarios.definitions import CaseDefinition

PROFILE = "health_queue"
FAULT = "delayed_health_checks"
AUX_PORT = 8110
AUX_COUNT = 12
CHECK_WORKERS = 2
CHECK_QUEUE_LIMIT = 64
CHECK_FRESHNESS = 1.0
WAVES_PER_WINDOW = 8
MIN_EXCLUDED_FRACTION = 0.60


def is_health_queue_case(case: CaseDefinition) -> bool:
    """Identify cases with queued background and serving-replica checks."""
    return case.workload.get("profile") == PROFILE


class HealthQueueBackend(HealthFeedbackBackend):
    """Share a bounded health-check worker pool across distinct services."""

    deadline_ms = 180
    checker_workers = CHECK_WORKERS
    work_seconds = 0.02
    wave_lead_seconds = 0.3
    supervisor_mode = "supervise_queued"
    capture_filter = f"ip and tcp and (port {SERVICE_PORT} or portrange {AUX_PORT}-{AUX_PORT + AUX_COUNT - 1}) and tcp[13] & 2 != 0"

    def __init__(self, case: CaseDefinition) -> None:
        super().__init__(case)
        self.large = self.observer.replace("client1", "catalog")
        self.fallback = f"{self.source_site}-catalog"
        self.capacities = {node: 4 if node == self.large else 1 for node in self.capacities}
        self.managed = (self.service, self.large)
        self.affected = self.kind == FAULT

    def _multisite_incident(self) -> MultisiteIncident:
        return MultisiteIncident(self, allowed_faults=frozenset({"none", FAULT}))

    def _start_services(self) -> None:
        super()._start_services()
        for index in range(AUX_COUNT):
            self._call(
                self.service,
                "serve",
                f"discovery-{index:02d}",
                AUX_PORT + index,
                1,
                self.work_seconds,
                detached=True,
            )

    def _supervisor_configuration(self) -> dict:
        return {
            "admin": self.hosts[self.proxy].address,
            "admin_port": ADMIN_PORT,
            "port": SERVICE_PORT,
            "workers": self.checker_workers,
            "queue_limit": CHECK_QUEUE_LIMIT,
            "interval": 0.2,
            "timeout": 0.5,
            "freshness": CHECK_FRESHNESS,
            "managed": list(self.managed),
            "targets": [
                {
                    "target": f"discovery-{index:02d}",
                    "node": f"discovery-{index:02d}",
                    "address": self.new_service.address,
                    "port": AUX_PORT + index,
                }
                for index in range(AUX_COUNT)
            ]
            + [
                {
                    "target": node,
                    "node": node,
                    "address": self.hosts[node].address,
                    "port": SERVICE_PORT,
                }
                for node in self.managed
            ],
        }

    def _wait_membership(self, *, excluded: bool) -> None:
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            members = {row["svname"]: row for row in self._stats() if row["svname"] in self.managed}
            if set(members) == set(self.managed) and all(
                (row["status"] == "MAINT") == excluded for row in members.values()
            ):
                return
            time.sleep(0.2)
        raise CommandError(f"queued supervisor did not set expected membership: {members}")

    def inject(self, case: CaseDefinition) -> None:
        """Allow queued work to settle after the checking route stops forwarding."""
        super().inject(case)
        if self.affected:
            time.sleep(20)

    def _window(self) -> dict:
        waves = [super(HealthQueueBackend, self)._window() for _ in range(WAVES_PER_WINDOW)]
        return {
            "requests": [row for wave in waves for row in wave["requests"]],
            "queues": [sample for wave in waves for sample in wave["queues"]],
        }

    def _history(self, filename: str, started: float, ended: float, field: str) -> list[dict]:
        return [
            row
            for line in self._docker(self.monitor, "cat", f"/tmp/{filename}.jsonl").splitlines()
            if started <= (row := json.loads(line))[field] <= ended
        ]

    def _measure(self, phase: str) -> list[float]:
        fractions = super()._measure(phase)
        data = self.evidence["phases"][phase]
        data["checker"] = self._history("checker-history", data["started"], data["ended"], "time")
        data["admissions"] = self._history(
            "probe-admission", data["started"], data["ended"], "scheduled"
        )
        return fractions

    def _check_workload(self, name: str, *, excluded: bool) -> set[str]:
        reasons = set()
        for window in self.evidence["phases"][name]["windows"]:
            rows = window["requests"]
            if len(rows) != len(self.measured_clients) * REQUESTS_PER_CLIENT * WAVES_PER_WINDOW:
                reasons.add(f"{name}:incomplete_workload")
            if any(row["status"] != 200 or row.get("body") not in self.capacities for row in rows):
                reasons.add(f"{name}:unexpected_service_response")
            fraction = sum(request_missed(row, self.deadline_ms) for row in rows) / len(rows)
            if (fraction >= self.case.validation.threshold) != excluded or (
                not excluded and fraction
            ):
                reasons.add(f"{name}:unexpected_service_impact")
            samples = window["queues"]
            if not samples:
                reasons.add(f"{name}:missing_balancer_samples")
                continue
            for node in self.capacities:
                states = [
                    row["status"] == "MAINT"
                    for sample in samples
                    for row in sample["rows"]
                    if row["svname"] == node
                ]
                if (
                    not states
                    or (
                        (node in self.managed and excluded)
                        and sum(states) / len(states) < MIN_EXCLUDED_FRACTION
                    )
                    or ((not excluded or node == self.fallback) and any(states))
                ):
                    reasons.add(f"{name}:{node}:unexpected_membership")
            if excluded and not any(
                int(row["qcur"] or 0) for sample in samples for row in sample["rows"]
            ):
                reasons.add(f"{name}:missing_service_queue")
        return reasons

    def _check_checker(self, name: str, *, gap: bool) -> set[str]:
        data = self.evidence["phases"][name]
        reasons = set()
        samples = data["checker"]
        if len(samples) < 10:
            return {f"{name}:missing_checker_samples"}
        if gap:
            if (
                max(row["queue_length"] for row in samples) != CHECK_QUEUE_LIMIT
                or samples[-1]["dropped"] <= samples[0]["dropped"]
            ):
                reasons.add(f"{name}:missing_check_queue_pressure")
            if not any(row["node"] in self.managed for row in data["admissions"]):
                reasons.add(f"{name}:missing_delayed_managed_checks")
            if not any(
                row["result"]["status"] != 200
                and row["node"].startswith("discovery-")
                and row["result"]["latency_ms"] >= 400
                for row in data["checks"]
            ):
                reasons.add(f"{name}:missing_slow_background_checks")
            if not any(row["active"] == self.checker_workers for row in samples):
                reasons.add(f"{name}:missing_busy_check_workers")
        else:
            if any(
                row["time"] - value > CHECK_FRESHNESS
                for row in samples
                for value in row["last_ok"].values()
            ):
                reasons.add(f"{name}:stale_healthy_checks")
            for target in self._supervisor_configuration()["targets"]:
                completed = [row for row in data["checks"] if row["target"] == target["target"]]
                if len(completed) < 3 or any(
                    row["result"]["status"] != 200 and row["begun"] >= data["started"]
                    for row in completed
                ):
                    reasons.add(f"{name}:{target['target']}:unhealthy_check_comparison")
        if any(
            row["result"]["status"] != 200 for row in data["checks"] if row["node"] in self.managed
        ):
            reasons.add(f"{name}:managed_check_network_failure")
        if any(
            row["result"].get("body") != row["node"]
            for row in data["checks"]
            if row["result"]["status"] == 200
        ):
            reasons.add(f"{name}:unexpected_check_responder")
        return reasons

    def _check_phase(self, name: str, *, gap: bool, excluded: bool) -> set[str]:
        return (
            self._check_routing(name, gap=gap)
            | self._check_direct(name, gap=gap)
            | self._check_workload(name, excluded=excluded)
            | self._check_checker(name, gap=gap)
        )

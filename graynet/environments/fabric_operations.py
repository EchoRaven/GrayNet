"""Run catalog, response, and checking services in one investigation environment."""

import statistics
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.fabric_health import request_missed
from graynet.environments.fabric_health_queue import CHECK_FRESHNESS, HealthQueueBackend
from graynet.environments.fabric_multisite import SITES, MultisiteIncident
from graynet.environments.http_body_workload import IMAGE_ROOT, LARGE, SOURCE, HttpBodyWorkload
from graynet.evaluation.validation import ValidationReport
from graynet.scenarios.definitions import CaseDefinition

FAULTS = {
    "none": (False, False),
    "background_forwarding_gap": (True, False),
    "incomplete_response": (False, True),
    "gap_and_incomplete_response": (True, True),
}
ALLOWED_MISS_FRACTION = 0.01


def combined_requests(window: dict) -> list[dict]:
    """Apply each service's response requirement to its actual requests."""
    return [
        {**row, "service": "catalog", "missed": request_missed(row, 180)}
        for row in window["requests"]
    ] + [{**row, "service": "responses"} for row in window["responses"]["requests"]]


class OperationsBackend(HealthQueueBackend):
    """Measure whether operational anomalies explain either service's failures."""

    def __init__(self, case: CaseDefinition) -> None:
        super().__init__(case)
        workers = case.workload.get("checker_workers")
        target = case.workload.get("response_site")
        large_bytes = case.workload.get("large_bytes", LARGE)
        if (
            workers not in (2, 64)
            or type(workers) is not int
            or target not in SITES
            or type(large_bytes) is not int
            or not 128 * 1024 <= large_bytes <= 2 * 1024 * 1024
            or case.validation.threshold != ALLOWED_MISS_FRACTION
        ):
            raise ValueError("invalid shared operations workload")
        self.checker_workers = workers
        self.initial_gap, self.initial_body = FAULTS[self.kind]
        self.initial_backlog = self.initial_gap and workers == 2
        if case.ground_truth.anomaly != (self.initial_body or self.initial_backlog):
            raise ValueError("service reference does not match the configured operations case")
        self.responses = HttpBodyWorkload(
            self,
            target_site=target,
            large_bytes=large_bytes,
            port_start=20000,
        )
        self.gap_active = False
        self.body_active = False

    def _multisite_incident(self) -> MultisiteIncident:
        return MultisiteIncident(self, allowed_faults=frozenset(FAULTS))

    def _deploy_lab(self, case: CaseDefinition, *, extra_sources=()) -> None:
        sources = (
            SOURCE,
            *(
                IMAGE_ROOT / name
                for name in ("Dockerfile", "Cargo.toml", "Cargo.lock", "src/main.rs")
            ),
        )
        super()._deploy_lab(case, extra_sources=(*extra_sources, *sources))

    def deploy(self, case: CaseDefinition) -> None:
        """Start both measured services and all normal checking targets."""
        super().deploy(case)
        self.responses.start_all()

    def _set_body(self, active: bool) -> None:
        self.responses.stop(self.responses.target)
        self.responses.start(self.responses.target, "previous" if active else "fixed")
        self.body_active = active

    def _set_gap(self, active: bool) -> None:
        endpoint = self.new_service
        if active:
            self._announce(endpoint, active=False)
            self._converge(endpoint, announced=False)
            for node in self.blockers:
                self._stop(node)
            self._announce(endpoint, active=True)
            self._converge(endpoint, announced=True, absent_at=self.blockers)
        else:
            for node in tuple(self.paused):
                self._resume(node)
            self._converge(endpoint, announced=True)
        self.gap_active = active
        self._wait_membership(excluded=active and self.checker_workers == 2)

    def inject(self, case: CaseDefinition) -> None:
        """Apply independent network and response faults without changing the tools."""
        if self.initial_gap:
            self._set_gap(True)
            time.sleep(20 if self.initial_backlog else 1)
        if self.initial_body:
            self._set_body(True)

    def _window(self) -> dict:
        with ThreadPoolExecutor(max_workers=2) as pool:
            catalog = pool.submit(super()._window)
            response = pool.submit(self.responses.window)
            window = catalog.result()
            window["responses"] = response.result()
        return window

    def _measure(self, phase: str) -> list[float]:
        super()._measure(phase)
        data = self.evidence["phases"][phase]
        data["catalog_impact"] = data["impact"]
        fractions = [
            sum(row["missed"] for row in combined_requests(window)) / len(combined_requests(window))
            for window in data["windows"]
        ]
        data["impact"] = {
            "service_violation": all(value >= self.case.validation.threshold for value in fractions)
        }
        return fractions

    def _check_monitor(self, phase: str, *, gap: bool, backlog: bool) -> set[str]:
        if backlog or not gap:
            return self._check_checker(phase, gap=gap)
        data = self.evidence["phases"][phase]
        samples = data["checker"]
        reasons = set()
        if len(samples) < 10 or any(
            row["time"] - stamp > CHECK_FRESHNESS
            for row in samples
            for stamp in row["last_ok"].values()
        ):
            reasons.add(f"{phase}:stale_managed_checks")
        if data["admissions"]:
            reasons.add(f"{phase}:unexpected_check_drops")
        for target in self._supervisor_configuration()["targets"]:
            checks = [row for row in data["checks"] if row["target"] == target["target"]]
            background = target["target"].startswith("discovery-")
            if len(checks) < 3 or any(
                (row["result"]["status"] != 200) != background for row in checks
            ):
                reasons.add(f"{phase}:{target['target']}:unexpected_check_result")
        return reasons

    def _check_operations_phase(self, phase: str, *, gap: bool, body: bool) -> set[str]:
        backlog = gap and self.checker_workers == 2
        reasons = self._check_routing(phase, gap=gap) | self._check_direct(phase, gap=gap)
        reasons |= self._check_workload(phase, excluded=backlog)
        reasons |= self._check_monitor(phase, gap=gap, backlog=backlog)
        data = self.evidence["phases"][phase]
        for window in data["windows"]:
            reasons |= self.responses.check_window(phase, window["responses"], body)
        if data["impact"]["service_violation"] != (backlog or body):
            reasons.add(f"{phase}:unexpected_combined_service_impact")
        return reasons

    def recover(self, case: CaseDefinition) -> None:
        """Measure each remaining failure after repairing the other mechanism."""
        if self.initial_body:
            self._set_body(False)
            self._measure("body_recovered")
            self._set_body(True)
        if self.initial_gap:
            self._set_gap(False)
            self._measure("network_recovered")
        if self.body_active:
            self._set_body(False)

    def validate(
        self,
        baseline: Sequence[float],
        incident: Sequence[float],
        recovery: Sequence[float] | None = None,
        *,
        phase: str = "incident",
    ) -> ValidationReport:
        """Check both services independently and audit the separate repairs."""
        reasons = self._check_operations_phase("baseline", gap=False, body=False)
        reasons |= self._check_operations_phase(phase, gap=self.initial_gap, body=self.initial_body)
        if recovery is not None:
            reasons |= self._check_operations_phase("recovery", gap=False, body=False)
            if self.initial_body:
                reasons |= self._check_operations_phase(
                    "body_recovered", gap=self.initial_gap, body=False
                )
            if self.initial_gap:
                reasons |= self._check_operations_phase(
                    "network_recovered", gap=False, body=self.initial_body
                )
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
        """Remove response helpers before destroying the shared catalog network."""
        try:
            self.responses.close()
        finally:
            super().teardown(case)

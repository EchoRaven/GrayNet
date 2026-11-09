"""Evaluate incomplete HTTP responses using the shared response workload."""

import statistics
import time

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_multisite import NETWORK, SITES
from graynet.environments.http_body_workload import (
    DEADLINE_MS,
    IMAGE_ROOT,
    IMAGES,
    LARGE,
    PORT,
    SMALL,
    SOURCE,
    WORKLOAD,
    HttpBodyWorkload,
    socket_calls,
)
from graynet.evaluation.validation import ValidationReport
from graynet.scenarios.definitions import CaseDefinition

__all__ = [
    "DEADLINE_MS",
    "IMAGE_ROOT",
    "IMAGES",
    "LARGE",
    "PORT",
    "SMALL",
    "SOURCE",
    "WORKLOAD",
    "HttpBodyBackend",
    "socket_calls",
]


class HttpBodyBackend(ContainerlabBackend):
    """Use the upstream library before and after its flush fix on the same network."""

    def __init__(self, case: CaseDefinition) -> None:
        self._initialize_lab(case)
        target = case.workload.get("target_site")
        large_bytes = case.workload.get("large_bytes", LARGE)
        if (
            case.network != NETWORK
            or target not in SITES
            or type(large_bytes) is not int
            or not 128 * 1024 <= large_bytes <= 2 * 1024 * 1024
            or case.fault not in ({"kind": "none"}, {"kind": "premature_http_shutdown"})
            or case.validation.metric != "request_miss_fraction"
            or not 3 <= case.validation.min_samples <= 5
        ):
            raise ValueError("invalid HTTP body case")
        self.responses = HttpBodyWorkload(self, target_site=target, large_bytes=large_bytes)
        self.hosts = self.responses.hosts
        self.clients = self.responses.clients
        self.replicas = self.responses.replicas
        self.target = self.responses.target
        self.large_bytes = large_bytes
        self.affected = case.fault["kind"] != "none"
        self.broken = False
        self.collectors = self.responses.collectors
        self.namespaces = self.responses.namespaces
        self.helpers = self.responses.helpers

    def _helper(self, node: str, *args: str) -> str:
        return self.responses.helper(node, *args)

    def _start(self, node: str, version: str) -> None:
        self.responses.start(node, version)

    def _stop(self, node: str) -> None:
        self.responses.stop(node)

    def deploy(self, case: CaseDefinition) -> None:
        """Run fixed services inside the existing replica namespaces."""
        sources = (
            SOURCE,
            *(
                IMAGE_ROOT / name
                for name in ("Dockerfile", "Cargo.toml", "Cargo.lock", "src/main.rs")
            ),
        )
        self._deploy_lab(case, extra_sources=sources)
        self._wait_for_routing()
        self.responses.start_all()

    def _rows(self, client: str) -> list[dict]:
        return self.responses.rows(client)

    def _window(self) -> dict:
        return self.responses.window()

    def inject(self, case: CaseDefinition) -> None:
        """Restart the selected replica with the earlier upstream library."""
        if self.affected:
            self._stop(self.target)
            self._start(self.target, "previous")
            self.broken = True

    def _measure(self, phase: str) -> list[float]:
        windows = [self._window() for _ in range(self.case.validation.min_samples)]
        fractions = [
            sum(row["missed"] for row in window["requests"]) / len(window["requests"])
            for window in windows
        ]
        self.evidence["phases"][phase] = {
            "windows": windows,
            "impact": {
                "service_violation": all(
                    value >= self.case.validation.threshold for value in fractions
                )
            },
        }
        return fractions

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        """Compare complete responses across clients, methods and sizes."""
        return self._measure(phase)

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """The selected library remains active for the entire investigation."""

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Record when the investigator received the incident windows."""
        self.evidence["investigation"] = {"started_at": time.time()}

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Repeat the workload after diagnosis with the same library active."""
        return self.validate(baseline, self._measure("agent_window"), phase="agent_window")

    def recover(self, case: CaseDefinition) -> None:
        """Restore the fixed library before the recovery measurements."""
        if self.broken:
            self._stop(self.target)
            self._start(self.target, "fixed")
            self.broken = False

    def _check_phase(self, phase: str, fault: bool) -> set[str]:
        data = self.evidence["phases"][phase]
        reasons = set()
        if data["impact"]["service_violation"] != fault:
            reasons.add(f"{phase}:unexpected_service_impact")
        for window in data["windows"]:
            reasons |= self.responses.check_window(phase, window, fault)
        return reasons

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Require complete controls and a server shutdown with a measured body gap."""
        reasons = self._check_phase("baseline", False) | self._check_phase(phase, self.affected)
        if recovery is not None:
            reasons |= self._check_phase("recovery", False)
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
        """Remove response helpers before destroying their owned network."""
        try:
            self.responses.close()
        finally:
            if self.owned:
                self._destroy_lab(case)

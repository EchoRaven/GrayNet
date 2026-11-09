"""Compare declared HTTP lengths with actual socket writes on the fabric."""

import json
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_multisite import NETWORK, SITES
from graynet.environments.fabric_tcp_close import tcp_packets
from graynet.evaluation.validation import ValidationReport
from graynet.paths import REPOSITORY_ROOT
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

WORKLOAD = "http_body_fabric"
SOURCE = REPOSITORY_ROOT / "environments/multisite_http_body/workload.py"
IMAGE_ROOT = REPOSITORY_ROOT / "docker/http-body"
IMAGES = {"previous": "graynet-http-body:previous", "fixed": "graynet-http-body:fixed"}
PORT = 8094
SMALL = 1024
LARGE = 512 * 1024
DEADLINE_MS = 4000
EVENT = re.compile(r"^(\d+\.\d+) (sendto|shutdown)\(\d+<TCP:\[([\d.]+):(\d+)->([\d.]+):(\d+)\]>")
RETURN = re.compile(r"\) = (-?\d+)")
WRITE_SIZE = re.compile(r", (\d+), MSG_NOSIGNAL, NULL, 0\)")


def socket_calls(raw: str) -> list[dict]:
    """Read the peer tuple and byte counts from actual strace records."""
    records = []
    for line in raw.splitlines():
        event, result = EVENT.match(line), RETURN.search(line)
        if event is None or result is None:
            continue
        stamp, operation, local, lport, peer, pport = event.groups()
        size = WRITE_SIZE.search(line)
        records.append(
            {
                "time": float(stamp),
                "operation": operation,
                "local": local,
                "local_port": int(lport),
                "peer": peer,
                "peer_port": int(pport),
                "requested_bytes": int(size[1]) if size else None,
                "return_value": int(result[1]),
            }
        )
    return sorted(records, key=lambda row: row["time"])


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
        assert self.network.hosts is not None
        self.hosts = self.network.hosts
        self.clients = tuple(f"{site}-client1" for site in SITES)
        self.replicas = tuple(f"{site}-api" for site in SITES)
        self.target = f"{target}-api"
        self.large_bytes = large_bytes
        self.affected = case.fault["kind"] != "none"
        self.broken = False
        self.collectors = (*self.clients, *self.replicas)
        self.namespaces: dict[str, str] = {}
        self.helpers: dict[str, str] = {}
        self.next_port = 30000 + SITES.index(target) * 1000
        self.code = SOURCE.read_text(encoding="utf-8")

    def _helper(self, node: str, *args: str) -> str:
        return run_process(["docker", "exec", self.helpers[node], *args], timeout=15).stdout

    def _start(self, node: str, version: str) -> None:
        helper = f"{self._container(node)}-body-helper"
        existing = run_process(
            ["docker", "ps", "-a", "--filter", f"name=^/{helper}$", "--format", "{{.ID}}"],
            timeout=10,
        ).stdout.strip()
        if existing:
            raise CommandError(f"refusing to reuse HTTP helper for {node}")
        self.helpers[node] = helper
        run_process(
            [
                "docker",
                "run",
                "-d",
                "--name",
                helper,
                "--network",
                f"container:{self._container(node)}",
                "--cap-add",
                "SYS_PTRACE",
                "--entrypoint",
                "strace",
                IMAGES[version],
                "-ff",
                "-ttt",
                "-yy",
                "-s",
                "96",
                "-e",
                "trace=sendto,shutdown",
                "-o",
                "/tmp/socket",
                "/usr/local/bin/graynet-http-body",
                f"{self.hosts[node].address}:{PORT}",
            ],
            timeout=20,
        )
        for _ in range(30):
            logs = run_process(["docker", "logs", helper], timeout=5).stderr
            if "listening at" in logs:
                return
            time.sleep(0.1)
        raise CommandError(f"HTTP body service did not start on {node}")

    def _stop(self, node: str) -> None:
        helper = self.helpers[node]
        run_process(["docker", "stop", "-t", "2", helper], timeout=10)
        run_process(["docker", "rm", helper], timeout=10)
        del self.helpers[node]

    def deploy(self, case: CaseDefinition) -> None:
        """Run fixed library helpers in the existing replica namespaces."""
        sources = (
            SOURCE,
            *(
                IMAGE_ROOT / name
                for name in ("Dockerfile", "Cargo.toml", "Cargo.lock", "src/main.rs")
            ),
        )
        self._deploy_lab(case, extra_sources=sources)
        self._wait_for_routing()
        pids = run_process(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Pid}}",
                *(self._container(node) for node in self.collectors),
            ],
            timeout=15,
        ).stdout.splitlines()
        self.namespaces = dict(zip(self.collectors, pids, strict=True))
        for image in IMAGES.values():
            info = json.loads(
                run_process(["docker", "image", "inspect", image], timeout=15).stdout
            )[0]
            self.evidence["images"][image] = {
                key: info.get(key) for key in ("Id", "RepoDigests", "Architecture")
            }
        for node in self.replicas:
            self._start(node, "fixed")

    def inject(self, case: CaseDefinition) -> None:
        """Restart the selected replica with the earlier upstream library."""
        if self.affected:
            self._stop(self.target)
            self._start(self.target, "previous")
            self.broken = True

    def _rows(self, client: str) -> list[dict]:
        rows = []
        for replica in self.replicas:
            for method in ("GET", "POST"):
                for size in (SMALL, self.large_bytes):
                    self.next_port += 1
                    rows.append(
                        {
                            "id": f"req-{self.next_port}",
                            "client": client,
                            "replica": replica,
                            "source": self.hosts[client].address,
                            "source_port": self.next_port,
                            "destination": self.hosts[replica].address,
                            "port": PORT,
                            "method": method,
                            "bytes": size,
                        }
                    )
        return rows

    def _window(self) -> dict:
        def send(client, rows):
            return json.loads(
                self._docker(client, "python3", "-c", self.code, json.dumps(rows), timeout=25)
            )

        batches = {client: self._rows(client) for client in self.clients}
        with capture_packets(
            self.namespaces,
            f"ip and tcp and port {PORT} and tcp[13] & 5 != 0",
            absolute_sequences=True,
        ) as captures:
            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                jobs = [pool.submit(send, client, rows) for client, rows in batches.items()]
                requests = [row for job in jobs for row in job.result()]
        calls = {
            node: socket_calls(self._helper(node, "sh", "-ec", "cat /tmp/socket.*"))
            for node in self.replicas
        }
        return {
            "requests": requests,
            "socket_calls": calls,
            "packets": tcp_packets(captures),
            "captures": captures,
        }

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
        reasons = set()
        data = self.evidence["phases"][phase]
        if data["impact"]["service_violation"] != fault:
            reasons.add(f"{phase}:unexpected_service_impact")
        for window in data["windows"]:
            for row in window["requests"]:
                affected = (
                    fault
                    and row["replica"] == self.target
                    and row["method"] == "POST"
                    and row["bytes"] == self.large_bytes
                )
                if (
                    row["missed"] != affected
                    or row["status_code"] != 200
                    or row["declared_body_bytes"] != row["bytes"]
                ):
                    reasons.add(f"{phase}:unexpected_request_outcome")
                calls = [
                    call
                    for call in window["socket_calls"][row["replica"]]
                    if (call["peer"], call["peer_port"]) == (row["source"], row["source_port"])
                ]
                shutdown = next(
                    (call["time"] for call in calls if call["operation"] == "shutdown"), None
                )
                if shutdown is None:
                    reasons.add(f"{phase}:missing_socket_shutdown")
                    continue
                accepted = sum(
                    max(0, call["return_value"])
                    for call in calls
                    if call["operation"] == "sendto" and call["time"] <= shutdown
                )
                if accepted != row["header_bytes"] + row["received_body_bytes"]:
                    reasons.add(f"{phase}:socket_bytes_do_not_match_client")
                ends = [
                    packet
                    for packet in window["packets"]
                    if packet["device"] == row["replica"]
                    and packet["source"] == row["destination"]
                    and packet["destination"] == row["source"]
                    and packet["destination_port"] == row["source_port"]
                ]
                if not any("F" in packet["flags"] for packet in ends) or any(
                    "R" in packet["flags"] for packet in ends
                ):
                    reasons.add(f"{phase}:unexpected_connection_termination")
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
        """Remove this run's library helpers before removing the fabric."""
        errors = []
        for node in tuple(self.helpers):
            try:
                self._stop(node)
            except CommandError as error:
                errors.append(str(error))
        if self.owned:
            self._destroy_lab(case)
        if errors:
            raise CommandError("HTTP helper cleanup failed: " + "; ".join(errors))

"""Reusable response workloads and socket evidence on a managed fabric."""

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_multisite import SITES
from graynet.environments.fabric_tcp_close import tcp_packets
from graynet.paths import REPOSITORY_ROOT
from graynet.runtime.commands import CommandError, run_process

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


class HttpBodyWorkload:
    """Run the response service inside an existing managed network."""

    def __init__(
        self,
        backend: ContainerlabBackend,
        *,
        target_site: str,
        large_bytes: int = LARGE,
        port_start: int | None = None,
    ) -> None:
        self.backend = backend
        assert backend.network.hosts is not None
        self.hosts = backend.network.hosts
        self.clients = tuple(f"{site}-client1" for site in SITES)
        self.replicas = tuple(f"{site}-api" for site in SITES)
        self.target = f"{target_site}-api"
        self.large_bytes = large_bytes
        self.collectors = (*self.clients, *self.replicas)
        self.namespaces: dict[str, str] = {}
        self.helpers: dict[str, str] = {}
        self.next_port = (
            port_start if port_start is not None else 30000 + SITES.index(target_site) * 1000
        )
        self.code = SOURCE.read_text(encoding="utf-8")

    def start_all(self) -> None:
        """Start fixed services and record their images and network namespaces."""
        pids = run_process(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Pid}}",
                *(self.backend._container(node) for node in self.collectors),
            ],
            timeout=15,
        ).stdout.splitlines()
        self.namespaces.update(zip(self.collectors, pids, strict=True))
        for image in IMAGES.values():
            info = json.loads(
                run_process(["docker", "image", "inspect", image], timeout=15).stdout
            )[0]
            self.backend.evidence["images"][image] = {
                key: info.get(key) for key in ("Id", "RepoDigests", "Architecture")
            }
        for node in self.replicas:
            self.start(node, "fixed")

    def close(self) -> None:
        """Remove every helper created by this workload."""
        errors = []
        for node in tuple(self.helpers):
            try:
                self.stop(node)
            except CommandError as error:
                errors.append(str(error))
        if errors:
            raise CommandError("HTTP helper cleanup failed: " + "; ".join(errors))

    def helper(self, node: str, *args: str) -> str:
        """Read observations from a helper owned by this workload."""
        return run_process(["docker", "exec", self.helpers[node], *args], timeout=15).stdout

    def start(self, node: str, version: str) -> None:
        """Start a response service under its actual socket-write tracer."""
        helper = f"{self.backend._container(node)}-body-helper"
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
                f"container:{self.backend._container(node)}",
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

    def stop(self, node: str) -> None:
        """Stop one response helper owned by this workload."""
        helper = self.helpers[node]
        run_process(["docker", "stop", "-t", "2", helper], timeout=10)
        run_process(["docker", "rm", helper], timeout=10)
        del self.helpers[node]

    def _row(self, client: str, replica: str, method: str, size: int) -> dict:
        self.next_port += 1
        return {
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

    def rows(self, client: str) -> list[dict]:
        """Plan the same method and size comparisons for every replica."""
        return [
            self._row(client, replica, method, size)
            for replica in self.replicas
            for method in ("GET", "POST")
            for size in (SMALL, self.large_bytes)
        ]

    def window(self) -> dict:
        """Measure complete responses and the corresponding socket observations."""
        return self._execute({client: self.rows(client) for client in self.clients})

    def probe(self, client: str, replica: str, method: str, size: int) -> dict:
        """Measure a fresh request with the same read-only socket observations."""
        return self._execute({client: [self._row(client, replica, method, size)]})

    def _execute(self, batches: dict[str, list[dict]]) -> dict:
        def send(client: str, rows: list[dict]) -> list[dict]:
            return json.loads(
                self.backend._docker(
                    client, "python3", "-c", self.code, json.dumps(rows), timeout=25
                )
            )

        with capture_packets(
            self.namespaces,
            f"ip and tcp and port {PORT} and tcp[13] & 5 != 0",
            absolute_sequences=True,
        ) as captures:
            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                jobs = [pool.submit(send, client, rows) for client, rows in batches.items()]
                requests = [row for job in jobs for row in job.result()]
        measured_ports = {(row["source"], row["source_port"]) for row in requests}
        calls = {
            node: [
                call
                for call in socket_calls(self.helper(node, "sh", "-ec", "cat /tmp/socket.*"))
                if (call["peer"], call["peer_port"]) in measured_ports
            ]
            for node in self.replicas
        }
        return {
            "requests": requests,
            "socket_calls": calls,
            "packets": tcp_packets(captures),
            "captures": captures,
        }

    def check_window(self, phase: str, window: dict, fault: bool) -> set[str]:
        """Check response scope, accepted bytes, and the initiating close."""
        reasons = set()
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

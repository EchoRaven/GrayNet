"""Live backend for the first, sustained cross-traffic scenario.

Run this on a Linux host with Docker and Containerlab. Only the host-side
validator imports it; none of these controls belong in an agent workspace.
"""

import json
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import math
import os
import platform
import re
import subprocess
import time
import threading
from pathlib import Path
from typing import Any

from graynet.case import CaseDefinition
from graynet.network import load_network
from graynet.runner import Phase
from graynet.validation import validate_sustained_case


class BackendCommandError(RuntimeError):
    pass


def _command(args: list[str], *, timeout: int = 30, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackendCommandError(f"command failed: {' '.join(args)}: {exc}") from exc
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()[-1200:]
        raise BackendCommandError(f"command failed ({result.returncode}): {' '.join(args)}: {detail}")
    return result


def _positive_int(value: Any, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _positive_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return float(value)


class ContainerlabBackend:
    """Run bounded fault primitives against a topology and environment profile."""

    def __init__(self, case: CaseDefinition):
        self.case = case
        self.network = load_network(case)
        self.LAB_NAME = self.network.lab_name
        self.NODES = self.network.nodes
        self.USER_SERVER_IP = self.network.policy.server_ip
        self.LOAD_SERVER_IP = self.network.background["server_ip"]
        self.client = case.workload["client"]
        self.server = case.workload["server"]
        self.load_client = self.network.background["client"]
        self.load_server = self.network.background["server"]
        self.queue_node = self.network.queue["node"]
        self.queue_interface = self.network.queue["interface"]
        self.owned = False
        self.evidence: dict[str, Any] = {"phases": {}}
        self.workload_lock = threading.Lock()
        self._monitor_stop = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._monitor_errors: list[str] = []
        self.duration = _positive_int(case.workload.get("duration_seconds"), "workload.duration_seconds")
        self.is_control = case.fault.get("kind") == "none"
        self.fault_duration = 180 if self.is_control else _positive_int(case.fault.get("duration_seconds"), "fault.duration_seconds")
        self.rate = 0.0 if self.is_control else _positive_number(case.fault.get("rate_mbps"), "fault.rate_mbps")
        if self.fault_duration <= self.duration * case.validation.min_samples:
            raise ValueError("fault duration must exceed the incident measurement window")
        if (
            case.workload.get("kind") != "iperf3"
            or (not self.is_control and (
                case.fault.get("kind") != "cross_traffic"
                or case.fault.get("client") != self.load_client
                or case.fault.get("server") != self.load_server
                or case.fault.get("server_ip") != self.LOAD_SERVER_IP
            ))
        ):
            raise ValueError("this backend only supports iperf3 and profile-defined cross traffic")

    def _container(self, node: str) -> str:
        if node not in self.NODES:
            raise ValueError(f"unknown node: {node}")
        return f"clab-{self.LAB_NAME}-{node}"

    def _docker(self, node: str, *args: str, timeout: int = 30, detached: bool = False) -> str:
        command = ["docker", "exec"]
        if detached:
            command.append("-d")
        command += [self._container(node), *args]
        return _command(command, timeout=timeout).stdout

    def _bgp_summary(self, node: str) -> dict[str, Any]:
        raw = self._docker(node, "vtysh", "-c", "show bgp ipv4 unicast summary json")
        start = raw.find("{")
        if start == -1:
            raise BackendCommandError(f"{node} did not return a BGP JSON summary: {raw[-500:]}")
        summary = json.loads(raw[start:])
        peers = summary.get("peers", {})
        if set(peers) != set(self.network.bgp_peers[node]) or any(peer.get("state") != "Established" for peer in peers.values()):
            raise BackendCommandError(f"{node} expected BGP sessions are not established: {peers}")
        return {"peers": {address: peer["state"] for address, peer in peers.items()}, "prefixes_received": {address: peer.get("pfxRcd") for address, peer in peers.items()}}

    def _route(self, node: str, destination: str, expected: str) -> str:
        route = self._docker(node, "ip", "route", "get", destination).strip()
        if expected not in route:
            raise BackendCommandError(f"{node} route to {destination} changed: {route}")
        return route

    def _qdisc(self) -> dict[str, int]:
        raw = self._docker(self.queue_node, "tc", "-s", "qdisc", "show", "dev", self.queue_interface)
        if "qdisc tbf" not in raw:
            raise BackendCommandError(f"primary-link shaper is absent: {raw}")
        matches = {key: re.search(rf"{key} (\d+)", raw) for key in ("dropped", "overlimits")}
        if any(match is None for match in matches.values()):
            raise BackendCommandError(f"cannot parse primary-link queue counters: {raw}")
        return {key: int(match.group(1)) for key, match in matches.items()}

    def _queue_snapshot(self) -> dict[str, Any]:
        raw = self._docker(self.queue_node, "tc", "-s", "qdisc", "show", "dev", self.queue_interface)
        backlog = re.search(r"backlog (\d+)b (\d+)p", raw)
        return {"timestamp": datetime.now(timezone.utc).isoformat(), "raw": raw.strip(),
                "backlog_bytes": int(backlog.group(1)) if backlog else None,
                "backlog_packets": int(backlog.group(2)) if backlog else None}

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        # Hold the sustained fault through measurements, agent startup, its
        # deadline, and the final integrity check. Never silently restart it.
        self.fault_duration = max(self.fault_duration, timeout_seconds + self.duration * self.case.validation.min_samples + 120)

    def _service_sample(self, duration: int) -> dict[str, Any]:
        with self.workload_lock:
            started = datetime.now(timezone.utc).isoformat()
            queue = []
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self._docker, self.client, "iperf3", "-c", self.USER_SERVER_IP,
                                     "-t", str(duration), "-J", timeout=duration + 20)
                while not future.done():
                    queue.append(self._queue_snapshot())
                    time.sleep(0.25)
                raw = future.result()
            data = json.loads(raw)
            if "error" in data:
                raise BackendCommandError(f"iperf3 error: {data['error']}")
            return {"started_at": started, "finished_at": datetime.now(timezone.utc).isoformat(),
                    "throughput_mbps": data["end"]["sum_received"]["bits_per_second"] / 1e6,
                    "iperf": data, "queue_samples": queue}

    def _host_bytes(self, node: str, direction: str) -> int:
        if node not in (self.load_client, self.load_server) or direction not in ("tx", "rx"):
            raise ValueError("unsupported host counter")
        raw = self._docker(node, "ip", "-j", "-s", "link", "show", "dev", self.network.background["interface"])
        try:
            return int(json.loads(raw)[0]["stats64"][direction]["bytes"])
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise BackendCommandError(f"cannot read {node} interface counters: {raw[-500:]}") from exc

    def _checks(self) -> dict[str, Any]:
        peers = {node: self._bgp_summary(node) for node in self.network.bgp_peers}
        routes = {name: self._route(route["node"], route["destination"], f"via {route['via']} dev {route['interface']}")
                  for name, route in self.network.routes.items()}
        ping = self._docker(self.client, "ping", "-c", "3", "-W", "1", self.USER_SERVER_IP, timeout=8)
        return {
            "bgp": peers,
            "routes": routes,
            "ping": ping.strip(),
        }

    def _load_running(self) -> bool:
        result = _command(["docker", "exec", self._container(self.load_client), "pgrep", "-x", "iperf3"], check=False)
        if result.returncode not in (0, 1):
            raise BackendCommandError(f"could not inspect cross traffic: {result.stderr.strip()}")
        return result.returncode == 0

    def deploy(self, case: CaseDefinition) -> None:
        if case != self.case:
            raise ValueError("backend was constructed for a different case")
        if platform.system() != "Linux" or os.geteuid() != 0:
            raise BackendCommandError("live validation requires root on a Linux Docker host")
        names = _command(["docker", "ps", "-a", "--format", "{{.Names}}"], timeout=15).stdout.splitlines()
        existing = set(names) & {self._container(node) for node in self.NODES}
        if existing:
            raise BackendCommandError(f"refusing to reuse an existing lab: {', '.join(sorted(existing))}")
        self.evidence["runtime"] = {
            "containerlab": _command(["containerlab", "version"], timeout=15).stdout.strip(),
            "docker": _command(["docker", "version", "--format", "{{.Server.Version}}"], timeout=15).stdout.strip(),
            "kernel": platform.release(), "architecture": platform.machine(), "python": platform.python_version(),
        }
        repository = Path(__file__).resolve().parents[1]
        revision = _command(["git", "-C", str(repository), "rev-parse", "HEAD"], check=False)
        self.evidence["runtime"]["git_revision"] = revision.stdout.strip() or None
        status = _command(["git", "-C", str(repository), "status", "--porcelain"], check=False)
        self.evidence["runtime"]["git_dirty"] = bool(status.stdout)
        sources = [*repository.joinpath("graynet").glob("*.py"), *case.directory.rglob("*")]
        sources += list(repository.joinpath("docker").rglob("*"))
        sources += [repository / "pyproject.toml", repository / "uv.lock"]
        # Include bound FRR configs for the healthy control, which reuses them.
        sources += [self.network.path, *self.network.bound_files]
        self.evidence["source_snapshot"] = {
            str(path.relative_to(repository)): {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                              "content": path.read_text(encoding="utf-8")}
            for path in sources if path.is_file() and "clab-" not in str(path)
        }
        self.evidence["images"] = {}
        for image in sorted({node["image"] for node in self.network.topology["topology"]["nodes"].values()}):
            info = json.loads(_command(["docker", "image", "inspect", image], timeout=15).stdout)[0]
            self.evidence["images"][image] = {key: info.get(key) for key in ("Id", "RepoDigests", "Architecture")}
        self.owned = True
        _command(["containerlab", "deploy", "--topo", str(case.topology)], timeout=240)
        self._wait_for_routing()
        self._docker(self.server, "iperf3", "-s", detached=True)
        self._docker(self.load_server, "iperf3", "-s", detached=True)
        time.sleep(1)
        self.evidence["post_deploy"] = self._checks()

    def _wait_for_routing(self) -> None:
        last_error: Exception | None = None
        for _ in range(30):
            try:
                self._bgp_summary("r1")
                self._bgp_summary("r2")
                return
            except (BackendCommandError, json.JSONDecodeError) as exc:
                last_error = exc
                time.sleep(1)
        raise BackendCommandError(f"BGP did not converge: {last_error}")

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        load_running = self._load_running()
        if phase == "incident" and self.is_control and load_running:
            raise BackendCommandError("cross traffic is unexpectedly active in the healthy control")
        if phase == "incident" and not self.is_control and not load_running:
            raise BackendCommandError("cross traffic ended before incident measurement")
        if phase != "incident" and load_running:
            raise BackendCommandError(f"cross traffic is unexpectedly active in {phase}")
        before = self._qdisc()
        tx_before = self._host_bytes(self.load_client, "tx")
        rx_before = self._host_bytes(self.load_server, "rx")
        started = time.monotonic()
        samples = []
        records = []
        for _ in range(case.validation.min_samples):
            record = self._service_sample(self.duration)
            records.append(record)
            samples.append(record["throughput_mbps"])
        elapsed = time.monotonic() - started
        tx_after = self._host_bytes(self.load_client, "tx")
        rx_after = self._host_bytes(self.load_server, "rx")
        load_tx_mbps = (tx_after - tx_before) * 8 / elapsed / 1_000_000
        load_rx_mbps = (rx_after - rx_before) * 8 / elapsed / 1_000_000
        if phase == "incident" and not self.is_control and not self._load_running():
            raise BackendCommandError("cross traffic ended during incident measurement")
        if phase == "incident" and not self.is_control and (load_tx_mbps < self.rate * 0.5 or load_rx_mbps < self.rate * 0.4):
            raise BackendCommandError(
                f"cross traffic did not traverse the network: {load_tx_mbps:.2f} Mbps sent, {load_rx_mbps:.2f} Mbps received"
            )
        checks = self._checks()
        after = self._qdisc()
        self.evidence["phases"][phase] = {
            "throughput_mbps": samples,
            "records": records,
            "checks": checks,
            "qdisc_before": before,
            "qdisc_after": after,
            "qdisc_delta": {key: after[key] - before[key] for key in before},
            "load_tx_mbps": load_tx_mbps,
            "load_rx_mbps": load_rx_mbps,
        }
        if phase == "incident" and not self.is_control and after["overlimits"] <= before["overlimits"]:
            raise BackendCommandError("primary-link queue did not register any shaper overlimits")
        if phase == "incident" and not self.is_control and not any(
            (sample["backlog_bytes"] or 0) > 0 for record in records for sample in record["queue_samples"]
        ):
            raise BackendCommandError("no queue backlog was observed during the incident workload")
        return samples

    def inject(self, case: CaseDefinition) -> None:
        if self._load_running():
            raise BackendCommandError("cross traffic was already running")
        if self.is_control:
            self.evidence["injection"] = {"kind": "none"}
            return
        self._docker(
            self.load_client, "iperf3", "-c", self.LOAD_SERVER_IP, "-u", "-b", f"{self.rate:g}M",
            "-l", "1200", "-t", str(self.fault_duration), detached=True,
        )
        time.sleep(1)
        if not self._load_running():
            raise BackendCommandError("cross traffic did not start")
        self.evidence["injection"] = {"rate_mbps": self.rate, "duration_seconds": self.fault_duration}

    def start_agent_window(self, case: CaseDefinition) -> None:
        self._monitor_stop.clear()
        self._monitor_errors = []
        self.evidence["agent_window"] = {"records": [], "checks": []}

        def observe() -> None:
            while not self._monitor_stop.is_set():
                try:
                    if self._load_running() == self.is_control:
                        raise BackendCommandError("fault state changed during the agent investigation")
                    record = self._service_sample(self.duration)
                    self.evidence["agent_window"]["records"].append(record)
                    self.evidence["agent_window"]["checks"].append(self._checks())
                except Exception as exc:
                    self._monitor_errors.append(f"{type(exc).__name__}: {exc}")
                    break

        self._monitor_thread = threading.Thread(target=observe, daemon=True)
        self._monitor_thread.start()

    def finish_agent_window(self, case: CaseDefinition, baseline: tuple[float, ...]) -> None:
        self._monitor_stop.set()
        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=self.duration + 45)
            if self._monitor_thread.is_alive():
                raise BackendCommandError("agent-window monitor did not stop")
        if self._monitor_errors:
            raise BackendCommandError("agent-window integrity failed: " + "; ".join(self._monitor_errors))
        if self._load_running() == self.is_control:
            raise BackendCommandError("fault state changed before the agent submitted")
        records = self.evidence["agent_window"]["records"]
        # Very short agent failures still receive a measured case-validity check.
        while len(records) < case.validation.min_samples:
            records.append(self._service_sample(self.duration))
        self.evidence["agent_window"]["final_checks"] = self._checks()
        report = validate_sustained_case(case.validation, baseline, [record["throughput_mbps"] for record in records])
        from dataclasses import asdict
        self.evidence["agent_window"]["validation"] = asdict(report)
        if not report.valid:
            raise BackendCommandError("case was not valid during diagnosis: " + ", ".join(report.reasons))

    def recover(self, case: CaseDefinition) -> None:
        if not self.owned:
            return
        result = _command(["docker", "exec", self._container(self.load_client), "pkill", "-x", "iperf3"], check=False)
        if result.returncode not in (0, 1):
            raise BackendCommandError(f"could not stop cross traffic: {result.stderr.strip()}")
        time.sleep(1)
        if self._load_running():
            raise BackendCommandError("cross traffic is still running after recovery")

    def teardown(self, case: CaseDefinition) -> None:
        self._monitor_stop.set()
        if self.owned:
            try:
                _command(["containerlab", "destroy", "--topo", str(case.topology), "--cleanup"], timeout=120)
            finally:
                self.owned = False


# Compatibility for existing imports; the implementation is profile-driven.
ContainerlabCongestionBackend = ContainerlabBackend

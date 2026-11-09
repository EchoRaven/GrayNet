"""Timed route and traffic changes for the shared HTTP edge lab."""

import json
import statistics
import time
from contextlib import contextmanager
from threading import Event, Thread
from typing import TYPE_CHECKING

from graynet.runtime.commands import CommandError

if TYPE_CHECKING:
    from graynet.environments.fabric import FabricBackend

NETWORK = "fabric_edge"
EDGE_KINDS = frozenset({"backup_congestion", "route_leak_congestion", "burst_congestion"})
EDGE_SCOPE = {
    "backup_congestion": ("client-rack:leaf1",),
    "route_leak_congestion": ("client-rack:leaf1",),
    "burst_congestion": ("client-rack:leaf1", "replica-rack:leaf4"),
}
EDGE_LINKS = {"spine1": 45, "spine2": 80}
SITE_PREFIX = "10.70.1.0/24"
STREAM = "/opt/graynet/edge_traffic.py"
STREAM_PID = "/tmp/graynet-edge-traffic.pid"
BIN_SECONDS = 0.004
BURST_MEAN_MBPS = 26
BURST_FIXTURE = "burst_profile.json"


def byte_schedule(samples: list[int], mean_mbps: int) -> list[int]:
    """Scale a measured sequence while preserving its relative byte volumes."""
    if not samples or any(type(n) is not int or n < 0 for n in samples) or sum(samples) == 0:
        raise ValueError("the traffic schedule needs nonnegative byte counts and a nonzero volume")
    target = mean_mbps * 1_000_000 * BIN_SECONDS * len(samples) / 8
    scale = target / sum(samples)
    return [round(value * scale) for value in samples]


def bgp_routes(table: dict) -> dict[str, list[dict]]:
    """Keep candidate AS paths and mark the paths BGP chose."""
    return {
        prefix: [
            {
                "as_path": route.get("path", ""),
                "next_hops": [hop["ip"] for hop in route.get("nexthops", []) if "ip" in hop],
                "peer": route.get("peerId"),
                "local_preference": route.get("localPref", 100),
                "selected": bool(route.get("bestpath") or route.get("multipath")),
            }
            for route in sorted(
                routes, key=lambda route: (route.get("peerId", ""), route.get("path", ""))
            )
        ]
        for prefix, routes in table["routes"].items()
    }


class FabricEdgeIncident:
    """Apply one incident and record phase changes separately from public observations."""

    def __init__(self, backend: "FabricBackend") -> None:
        self.backend = backend
        self.kind = backend.kind
        self.sender = "aux2" if self.kind == "burst_congestion" else "aux1"
        self.source = backend.hosts[self.sender].address
        self.destination = backend.hosts["client1"].address
        self.profile: list[int] = []
        self.sending = False
        self.policy_changed = False

    def prepare(self) -> None:
        """Configure the same link capacities and telemetry before every baseline."""
        for node, rate in EDGE_LINKS.items():
            self.backend._ns(
                node,
                "tc",
                "qdisc",
                "replace",
                "dev",
                "eth1",
                "root",
                "tbf",
                "rate",
                f"{rate}mbit",
                "burst",
                "8kb",
                "limit",
                "128kb",
            )
        self.backend._docker(
            "client1", "python3", STREAM, "receive", self.destination, detached=True
        )

    def inject(self) -> None:
        """Measure the earlier interval before changing the path or traffic timing."""
        if self.kind == "burst_congestion":
            fixture = self.backend.case.topology.parent / BURST_FIXTURE
            profile = json.loads(fixture.read_text(encoding="utf-8"))
            self.profile = byte_schedule(profile["ingress_bytes"], BURST_MEAN_MBPS)
            self.backend.evidence["traffic_profile"] = profile | {
                "lab_interval_ms": BIN_SECONDS * 1000,
                "lab_bin_bytes": self.profile,
            }
            self._start_stream(self._smooth())
        else:
            mean = 91 if self.kind == "backup_congestion" else 50
            self._start_stream(byte_schedule([1], mean))

        self.backend._measure_phase("earlier")
        if self.kind == "burst_congestion":
            self._stop_stream()
            self._start_stream(self.profile)
        else:
            self.policy_changed = True
            self._change_policy(active=True)
            self._wait_for_path()

    def recover(self) -> None:
        """Restore routing or smooth the same offered burst volume for recovery."""
        if self.policy_changed:
            self._change_policy(active=False)
            self.policy_changed = False
            self._wait_for_path()
        if self.kind != "route_leak_congestion":
            self._stop_stream()
        if self.kind == "burst_congestion" and self.profile:
            self._start_stream(self._smooth())

    def _smooth(self) -> list[int]:
        total, count = sum(self.profile), len(self.profile)
        return [(index + 1) * total // count - index * total // count for index in range(count)]

    def _change_policy(self, *, active: bool) -> None:
        if self.kind == "backup_congestion":
            node, asn, peer = "spine2", "65202", "172.30.3.5"
            policy = "neighbor 172.30.3.5 route-map SITE-EXPORT out"
            if not active:
                policy = f"no {policy}"
        else:
            node, asn, peer = "spine1", "65201", "172.30.5.2"
            name = "PEER-EXPORT" if active else "PEER-CLOSED"
            policy = f"neighbor {peer} route-map {name} out"
        self.backend._docker(
            node,
            "vtysh",
            "-c",
            "configure terminal",
            "-c",
            f"router bgp {asn}",
            "-c",
            "address-family ipv4 unicast",
            "-c",
            policy,
        )
        self.backend._docker(node, "vtysh", "-c", f"clear bgp ipv4 unicast {peer} soft out")

    def _wait_for_path(self) -> None:
        node = "spine2" if self.kind == "route_leak_congestion" else "leaf3"
        direct = "172.30.1.5" if node == "spine2" else "172.30.3.6"
        alternate = "172.30.5.1" if node == "spine2" else "172.30.3.2"
        gateway = alternate if self.policy_changed else direct
        for _ in range(25):
            route = json.loads(self.backend._ns(node, "ip", "-j", "route", "get", self.destination))
            if route and route[0].get("gateway") == gateway:
                return
            time.sleep(0.2)
        raise CommandError(f"the expected route to the client site did not converge on {node}")

    def _start_stream(self, profile: list[int]) -> None:
        self.sending = True
        self.backend._docker(
            self.sender,
            "python3",
            STREAM,
            "send",
            self.source,
            self.destination,
            str(BIN_SECONDS),
            json.dumps(profile),
            detached=True,
        )
        for _ in range(20):
            if self.stream_running():
                return
            time.sleep(0.1)
        raise CommandError("bulk traffic failed to start")

    def stream_running(self) -> bool:
        """Confirm the workload stays active while the agent investigates."""
        return (
            self.backend._docker(
                self.sender,
                "sh",
                "-c",
                f'test -s {STREAM_PID} && kill -0 "$(cat {STREAM_PID})" && echo running || true',
            ).strip()
            == "running"
        )

    def _stop_stream(self) -> None:
        if not self.sending:
            return
        self.backend._docker(
            self.sender,
            "sh",
            "-c",
            f'if test -s {STREAM_PID}; then kill "$(cat {STREAM_PID})" 2>/dev/null || true; '
            f"rm {STREAM_PID}; fi",
        )
        self.sending = False
        time.sleep(0.12)

    def capture_routes(self) -> dict[str, dict[str, list[dict]]]:
        """Capture live selected BGP paths without exposing private policy commands."""
        return {
            node: bgp_routes(
                json.loads(self.backend._docker(node, "vtysh", "-c", "show bgp ipv4 unicast json"))
            )
            for node in sorted(self.backend.namespaces)
        }

    def affected(self, row: dict) -> bool:
        """Identify the traffic cohort without using its measured outcome."""
        return row["client_rack"] == "leaf1" and (
            self.kind != "burst_congestion" or row["replica_rack"] == "leaf4"
        )

    @contextmanager
    def sample_queues(self):
        """Collect timestamped queue counters while HTTP requests are active."""
        samples = {f"{node}:eth1": [] for node in EDGE_LINKS}
        stop = Event()
        errors = []

        def sample() -> None:
            try:
                while not stop.is_set():
                    for node in EDGE_LINKS:
                        data = json.loads(
                            self.backend._ns(node, "tc", "-j", "-s", "qdisc", "show", "dev", "eth1")
                        )
                        queue = next(row for row in data if row.get("root"))
                        samples[f"{node}:eth1"].append(
                            {
                                "time": round(time.time(), 4),
                                "bytes": queue["bytes"],
                                "drops": queue["drops"],
                                "backlog_bytes": queue["backlog"],
                            }
                        )
                    stop.wait(0.012)
            except (CommandError, KeyError, StopIteration, ValueError) as exc:
                errors.append(exc)

        worker = Thread(target=sample)
        worker.start()
        try:
            yield samples
        finally:
            stop.set()
            worker.join()
        if errors:
            raise CommandError(f"queue telemetry failed: {errors[0]}")

    def validate(self, phase: dict, *, recovered: bool) -> list[str]:
        """Require the observed path change and queue impact for each incident."""
        earlier = self.backend.evidence["phases"]["earlier"]
        old = earlier["selected_routes"]
        new = phase["selected_routes"]
        queue = "spine1:eth1"
        congested = [
            window["queues"][queue]["drops"] > 0 or window["queues"][queue]["backlog_packets"] > 0
            for window in phase["windows"]
        ]
        reasons = []
        if sum(congested) < 2:
            reasons.append("incident:expected_queue_did_not_fill")
        if self.kind == "backup_congestion":
            if self._paths(old, "leaf3") != {"65202 65101"} or self._paths(new, "leaf3") != {
                "65201 65101"
            }:
                reasons.append("incident:prefix_withdrawal_did_not_shift_return_path")
            if not any(
                window["queues"]["spine2:eth1"]["drops"] > 0 for window in earlier["windows"]
            ):
                reasons.append("earlier:surge_did_not_fill_primary")
            if statistics.median(phase["miss_fractions"]) <= statistics.median(
                earlier["miss_fractions"]
            ):
                reasons.append("incident:failover_did_not_worsen_service")
        elif self.kind == "route_leak_congestion":
            if (
                self._paths(old, "spine2") != {"65101"}
                or self._paths(new, "spine2") != {"65201 65101"}
                or self._paths(new, "leaf3") != {"65202 65201 65101"}
            ):
                reasons.append("incident:leaked_path_not_selected")
        else:
            if old != new:
                reasons.append("incident:routes_changed_during_bursts")
            if (
                sum(
                    _queue_filled_and_drained(window["queue_samples"][queue])
                    for window in phase["windows"]
                )
                < 2
            ):
                reasons.append("incident:queue_did_not_fill_and_drain")
        if self.kind != "backup_congestion" and any(
            value > self.backend.case.validation.recovery_tolerance
            for value in earlier["miss_fractions"]
        ):
            reasons.append("earlier:comparison_workload_degraded")
        if recovered and self.backend.evidence["phases"]["recovery"]["selected_routes"] != old:
            reasons.append("recovery:earlier_paths_not_restored")
        return reasons

    @staticmethod
    def _paths(snapshot: dict, node: str) -> set[str]:
        return {
            route["as_path"] for route in snapshot[node].get(SITE_PREFIX, []) if route["selected"]
        }


def _queue_filled_and_drained(samples: list[dict]) -> bool:
    levels = [sample["backlog_bytes"] for sample in samples]
    return any(before > 0 and after == 0 for before, after in zip(levels, levels[1:], strict=False))

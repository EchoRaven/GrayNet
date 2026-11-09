"""Observe retained routes and delayed failover after routing jobs stop."""

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.base import Phase
from graynet.environments.fabric import FabricBackend, missed
from graynet.environments.fabric_capture import HTTP_HANDSHAKES, attach_paths, capture_packets
from graynet.environments.fabric_multisite import NETWORK, SITES, MultisiteIncident
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError
from graynet.scenarios.definitions import CaseDefinition

CONTROL_PROFILE = "control_plane"
CONTROL_FAULT = "maintenance_stall"
CONTROL_PHASES = ("baseline", "earlier", "transition", "incident")
EARLY_HOLD = 12
LATE_HOLD = 26
DEADLINE_MS = 40
QUERIES_PER_PAIR = 5
SPARE_LINK_MBPS = 80
LONG_LINK_DELAY_MS = 60
CHANGE_ID = "CHG-8134"
JOB_GROUP = "backbone-routing"


def is_control_case(case: CaseDefinition) -> bool:
    """Identify the control plane workload before selecting a fabric backend."""
    return case.workload.get("profile") == CONTROL_PROFILE


class ControlPlaneBackend(FabricBackend):
    """Validate delayed routing changes and backup congestion on the shared fabric."""

    # Keep HTTP send batching from competing with the short network deadline.
    tcp_nodelay = True

    def __init__(self, case: CaseDefinition) -> None:
        if case.network != NETWORK:
            raise ValueError("control plane cases use the multisite fabric")
        super().__init__(case)
        self.replicas = {node: host for node, host in self.replicas.items() if host.role == "aux"}
        self.limit_ms = DEADLINE_MS
        self.receiver_site = self.multisite.clients
        self.first_site = self.multisite.services
        self.second_site = next(
            site for site in SITES if site not in (self.receiver_site, self.first_site)
        )
        self.backup_delay = case.workload.get("backup_delay_ms", 0)
        if type(self.backup_delay) is not int or self.backup_delay not in (0, LONG_LINK_DELAY_MS):
            raise ValueError("invalid intersite backup delay")
        self.service_sites = (self.first_site, self.second_site)
        self.controllers = {
            f"{self.first_site}-b1": EARLY_HOLD,
            f"{self.second_site}-b1": LATE_HOLD,
        }
        self.spine_peers: dict[str, dict[str, str]] = {}
        self.wan_links: dict[str, str] = {}
        self.paused: list[str] = []
        self.events: list[dict] = []
        self.collector_cache: dict[str, dict] = {}

    def _multisite_incident(self) -> MultisiteIncident:
        return MultisiteIncident(self, allowed_faults=frozenset({"none", CONTROL_FAULT}))

    def _vtysh(self, node: str, *commands: str) -> str:
        arguments = [arg for statement in commands for arg in ("-c", statement)]
        return self._docker(node, "vtysh", *arguments)

    def _summaries(self, node: str) -> dict:
        return json.loads(self._vtysh(node, "show bgp ipv4 unicast summary json"))

    def deploy(self, case: CaseDefinition) -> None:
        """Install both peer hold times and start the matched background transfers."""
        super().deploy(case)
        for left, right in self.links:
            first, second = left.split(":"), right.split(":")
            for (node, interface), (peer, remote) in ((first, second), (second, first)):
                site = node.split("-")[0]
                if node in (f"{site}-s1", f"{site}-s2"):
                    if peer in (f"{site}-b1", f"{site}-b2"):
                        self.spine_peers.setdefault(node, {})[peer[-2:]] = self.multisite._address(
                            peer, remote
                        )
                if (
                    node == f"{site}-b2"
                    and site in self.service_sites
                    and peer == f"{self.receiver_site}-b2"
                ):
                    self.wan_links[site] = f"{node}:{interface}"
                if (
                    node == f"{site}-b2"
                    and site in self.service_sites
                    and peer in {f"{other}-b2" for other in self.service_sites if other != site}
                ):
                    self._spare_link(node, interface)

        for node, hold in self.controllers.items():
            summary = self._summaries(node)
            self._vtysh(
                node,
                "configure terminal",
                f"router bgp {summary['as']}",
                *(f"neighbor {peer} timers 1 {hold}" for peer in summary["peers"]),
            )
            self._vtysh(node, "clear bgp ipv4 unicast *")
        self._wait_for_routing()
        self.multisite.start_transfer(f"{self.second_site}-catalog")
        self._wait_paths(())

    def _spare_link(self, node: str, interface: str) -> None:
        self._ns(
            node,
            "tc",
            "qdisc",
            "replace",
            "dev",
            interface,
            "root",
            "handle",
            "1:",
            "tbf",
            "rate",
            f"{SPARE_LINK_MBPS}mbit",
            "burst",
            "8kb",
            "limit",
            "1mb",
        )
        self.multisite.ports[f"{node}:{interface}"] = SPARE_LINK_MBPS
        if self.backup_delay and node == f"{self.first_site}-b2":
            self._ns(
                node,
                "tc",
                "qdisc",
                "replace",
                "dev",
                interface,
                "parent",
                "1:1",
                "netem",
                "delay",
                f"{self.backup_delay}ms",
            )

    def _paths(self) -> dict:
        return {
            node: {
                address: json.loads(self._ns(node, "ip", "-j", "route", "get", address))[0]
                for address in self.multisite.destinations
            }
            for node in self.spine_peers
            if node[:3] in self.service_sites
        }

    def _paths_match(self, paths: dict, fallback: tuple[str, ...]) -> bool:
        return all(
            all(
                route.get("gateway")
                == self.spine_peers[node]["b2" if node[:3] in fallback else "b1"]
                for route in rows.values()
            )
            for node, rows in paths.items()
        )

    def _wait_paths(self, fallback: tuple[str, ...]) -> None:
        deadline = time.monotonic() + LATE_HOLD + 10
        while time.monotonic() < deadline:
            if self._paths_match(self._paths(), fallback):
                return
            time.sleep(0.2)
        raise CommandError("the primary and backup paths did not reach the measured state")

    def _process_state(self, node: str) -> str:
        state = self._docker(
            node,
            "sh",
            "-ec",
            """pid="$(pidof bgpd)"; if test -n "$pid"; then awk '/^State:/ {print $2}' "/proc/$pid/status"; fi""",
        ).strip()
        if state == "T":
            return "stopped"
        return "running" if state in ("R", "S", "D", "I") else "unavailable"

    def _operational_snapshot(self) -> dict:
        peers = {}
        rib = {}
        for node, neighbors in self.spine_peers.items():
            summary = self._summaries(node)["peers"]
            primary = neighbors["b1"]
            detailed = json.loads(self._vtysh(node, f"show bgp neighbors {primary} json"))[primary]
            peers[node] = {
                "peers": {ip: item["state"] for ip, item in summary.items()},
                "primary_peer": primary,
                "hold_ms": detailed.get("bgpTimerHoldTimeMsecs"),
                "last_reset": detailed.get("lastResetDueTo"),
                "last_notification": detailed.get("lastNotificationReason"),
            }
            rib[node] = json.loads(self._ns(node, "ip", "-j", "route", "show", "protocol", "bgp"))
        interfaces = {}
        borders = [f"{site}-b{side}" for site in SITES for side in (1, 2)]
        for node in borders:
            interfaces[node] = {
                row["ifname"]: "LOWER_UP" in row["flags"]
                for row in json.loads(self._ns(node, "ip", "-j", "link", "show"))
                if row["ifname"] in self.network.policy.interfaces[node]
            }
        return {
            "observed_at": time.time(),
            "routes": self._paths(),
            "sessions": peers,
            "processes": {node: self._process_state(node) for node in borders},
            "carrier": interfaces,
            "rib": rib,
        }

    def _change_processes(self, suspend: bool) -> None:
        if suspend:
            self.events.append(
                {
                    "time": time.time(),
                    "change_id": CHANGE_ID,
                    "event": "scheduled",
                    "requested_site": self.first_site,
                    "job_group": JOB_GROUP,
                }
            )
        # A group lookup dispatches the request to all jobs in the shared logical group.
        targets = self.controllers if suspend else tuple(self.paused)
        for node in targets:
            if suspend:
                self.paused.append(node)
                self._docker(
                    node, "sh", "-ec", 'kill -STOP "$(pidof watchfrr)"; kill -STOP "$(pidof bgpd)"'
                )
            else:
                self._docker(
                    node, "sh", "-ec", 'kill -CONT "$(pidof bgpd)"; kill -CONT "$(pidof watchfrr)"'
                )
                self.paused.remove(node)
            self.events.append(
                {
                    "time": time.time(),
                    "change_id": CHANGE_ID,
                    "event": "dispatched",
                    "site": node[:3],
                    "node": node,
                    "job_group": JOB_GROUP,
                    "action": "suspend" if suspend else "resume",
                }
            )

    def inject(self, case: CaseDefinition) -> None:
        """Measure the holdover and staggered route expiry from actual peer timers."""
        self._change_processes(True)
        self._measure("earlier", count=1)
        if self.kind == "none":
            self._change_processes(False)
            self._wait_paths(())
        else:
            self._wait_paths((self.first_site,))
        self._measure("transition", count=1)
        self._wait_paths(self.service_sites if self.kind == CONTROL_FAULT else ())

    def _sample(self) -> dict:
        batches = {
            node: self._batch(node, replicas=tuple(self.replicas), count=QUERIES_PER_PAIR)
            for node in self.clients
        }
        # Each site polls its neighbor over the same network as application traffic.
        for collector, site in zip(SITES, (*SITES[1:], SITES[0]), strict=True):
            client = f"{collector}-client2"
            poll = self._batch(client, replicas=(f"{site}-catalog",), count=1)[0]
            batches[client].append({**poll, "collector_target": site})
        started = time.time()
        queues_before = self._queues()
        with capture_packets(self.namespaces, HTTP_HANDSHAKES) as captures:
            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                pending = [
                    pool.submit(self._request, node, batch) for node, batch in batches.items()
                ]
                rows = [row for task in pending for row in task.result()]
        attach_paths(rows, captures)
        queues = {
            link: {
                "bytes": row["bytes"] - queues_before[link]["bytes"],
                "drops": row["drops"] - queues_before[link]["drops"],
                "backlog_bytes": row["backlog"],
            }
            for link, row in self._queues().items()
        }
        control = self._operational_snapshot()
        return {
            "requests": [row for row in rows if "collector_target" not in row],
            "collector": self._collector_records(rows, control),
            "captures": captures,
            "queues": queues,
            "start_time": started,
            "end_time": time.time(),
            "control": control,
        }

    def _collector_records(self, rows: list[dict], snapshot: dict) -> dict:
        records = {}
        for row in rows:
            site = row.get("collector_target")
            if site is None:
                continue
            available = not missed(row, DEADLINE_MS)
            if available:
                self.collector_cache[site] = {
                    "observed_at": snapshot["observed_at"],
                    "routing_processes": {
                        node: state
                        for node, state in snapshot["processes"].items()
                        if node.startswith(site + "-")
                    },
                    "peer_sessions": {
                        node: state["peers"]
                        for node, state in snapshot["sessions"].items()
                        if node.startswith(site + "-")
                    },
                }
            records[site] = {
                "source": row["client"],
                "destination": row["replica"],
                "attempted_at": row["started_at"],
                "latency_ms": row["latency_ms"],
                "result": "received" if available else "deadline_missed",
                "last_successful_record": self.collector_cache.get(site),
            }
        return records

    def _measure(self, phase: str, count: int) -> list[float]:
        windows = [self._sample() for _ in range(count)]
        fractions = [
            sum(missed(row, DEADLINE_MS) for row in window["requests"]) / len(window["requests"])
            for window in windows
        ]
        self.evidence["phases"][phase] = {
            "windows": windows,
            "replica_logs": {node: self._read_replica_log(node) for node in self.replicas},
            "impact": {
                "service_violation": all(f >= self.case.validation.threshold for f in fractions)
            },
        }
        self.evidence["change_events"] = list(self.events)
        return fractions

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        """Measure repeated windows for the reference, incident, and recovery."""
        return self._measure(phase, count=case.validation.min_samples)

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Keep the observed control and forwarding state active during diagnosis."""
        self.evidence["investigation"] = {"started": time.time(), "probes": []}

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Check traffic and route state after investigation and before recovery."""
        current = self._measure("agent_window", count=case.validation.min_samples)
        return self.validate(baseline, current, phase="agent_window")

    def recover(self, case: CaseDefinition) -> None:
        """Resume routing jobs and wait for the original primary paths."""
        if self.paused:
            self._change_processes(False)
            self._wait_for_routing()
            self._wait_paths(())

    def _affected_site(self, row: dict, fallback: tuple[str, ...]) -> str | None:
        client_site, service_site = row["client"][:3], row["replica"][:3]
        if client_site == self.receiver_site and service_site in fallback:
            return service_site
        if service_site == self.receiver_site and client_site in fallback:
            return client_site
        return None

    def _long_backup_pair(self, row: dict, fallback: tuple[str, ...]) -> bool:
        return bool(
            self.backup_delay
            and self.first_site in fallback
            and {row["client"][:3], row["replica"][:3]} == set(self.service_sites)
        )

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Verify timer phases, real backup traffic, drops and affected request pairs."""
        long = self.kind == CONTROL_FAULT
        phases = {
            "baseline": ((), "running"),
            "earlier": ((), "stopped"),
            "transition": ((self.first_site,) if long else (), "stopped" if long else "running"),
            phase: (self.service_sites if long else (), "stopped" if long else "running"),
        }
        if recovery is not None:
            phases["recovery"] = ((), "running")
        reasons = set()
        for name, (fallback, state) in phases.items():
            data = self.evidence["phases"][name]
            comparison_groups: dict[tuple[str, str], list[bool]] = {}
            if data["impact"]["service_violation"] != bool(fallback):
                reasons.add(f"{name}:unexpected_service_impact")
            for window in data["windows"]:
                control = window["control"]
                for site, poll in window["collector"].items():
                    route = {"client": poll["source"], "replica": poll["destination"]}
                    expected = self._affected_site(route, fallback) or self._long_backup_pair(
                        route, fallback
                    )
                    if poll["last_successful_record"] is None:
                        reasons.add(f"{name}:{site}:collector_has_no_reference")
                    if bool(expected) != (poll["result"] == "deadline_missed"):
                        reasons.add(f"{name}:{site}:unexpected_collector_outcome")
                if not self._paths_match(control["routes"], fallback):
                    reasons.add(f"{name}:unexpected_forwarding")
                if any(
                    value != (state if node in self.controllers else "running")
                    for node, value in control["processes"].items()
                ):
                    reasons.add(f"{name}:unexpected_process_state")
                if not all(
                    value for links in control["carrier"].values() for value in links.values()
                ):
                    reasons.add(f"{name}:physical_link_down")
                if any(
                    (entry["peers"][entry["primary_peer"]] != "Established")
                    != (node[:3] in fallback)
                    for node, entry in control["sessions"].items()
                ):
                    reasons.add(f"{name}:unexpected_session_state")
                groups = {}
                for row in window["requests"]:
                    groups.setdefault((row["client"], row["replica"]), []).append(row)
                for (client, service), rows in groups.items():
                    fraction = sum(missed(row, DEADLINE_MS) for row in rows) / len(rows)
                    affected = self._affected_site(rows[0], fallback)
                    delayed = self._long_backup_pair(rows[0], fallback)
                    if delayed and (fraction < 0.8 or any(row["status"] != "ok" for row in rows)):
                        reasons.add(f"{name}:{client}/{service}:missing_backup_delay")
                    elif affected and fraction < 0.6:
                        reasons.add(f"{name}:{client}/{service}:unexpected_request_outcome")
                    elif not affected and not delayed:
                        comparison_groups.setdefault((client, service), []).extend(
                            missed(row, DEADLINE_MS) for row in rows
                        )
                if any(window["queues"][self.wan_links[site]]["drops"] <= 0 for site in fallback):
                    reasons.add(f"{name}:backup_did_not_drop_traffic")
            for (client, service), misses in comparison_groups.items():
                if sum(misses) / len(misses) > 0.2:
                    reasons.add(f"{name}:{client}/{service}:unexpected_request_outcome")
        if any(not self.multisite.stream_running(f"{site}-catalog") for site in self.service_sites):
            reasons.add("background_traffic_ended")
        base, during = statistics.median(baseline), statistics.median(incident)
        after = statistics.median(recovery) if recovery is not None else None
        return ValidationReport(
            not reasons,
            tuple(sorted(reasons)),
            base,
            during,
            after,
            None,
            during - base,
            None,
            abs(after - base) if after is not None else None,
        )

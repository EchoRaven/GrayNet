"""Independent routing and HTTP worker faults on the three-site fabric."""

import json
import statistics
import time
from collections import Counter
from itertools import permutations
from typing import TYPE_CHECKING

from graynet.environments.fabric_edge import (
    BIN_SECONDS,
    BULK_PORT,
    STREAM,
    STREAM_PID,
    bgp_routes,
    byte_schedule,
)
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError

if TYPE_CHECKING:
    from graynet.environments.fabric import FabricBackend

NETWORK = "multisite"
SITES = ("iad", "ord", "sjc")
PLACEMENTS = tuple(permutations(SITES, 2))
NETWORK_FAULT = "backbone_detour"
APPLICATION_FAULT = "worker_stall"
COMBINED_FAULT = "detour_and_stall"
FAULTS = frozenset({"none", NETWORK_FAULT, APPLICATION_FAULT, COMBINED_FAULT})
CAPACITIES_MBPS = {"b1": 100, "b2": 16}
BULK_MBPS = 22
WORKERS = 4
TRIGGER_USER_AGENT = "Mozilla/5.0 (compatible) / mobile"
CLASSIFICATION_RULE = "/tmp/graynet-http-classification"
WORKER_LOG = "/tmp/graynet-http-workers.jsonl"
POLICY = "BACKBONE-STEERING"
PREFIX_LIST = "STEERING-DESTINATIONS"
MIN_COHORT_MISS_FRACTION = 0.50
MIN_PATH_COVERAGE = 0.80


class MultisiteIncident:
    """Apply and independently verify the two incident mechanisms."""

    def __init__(self, backend: "FabricBackend", *, allowed_faults: frozenset[str] = FAULTS):
        self.backend = backend
        case = backend.case
        placement = case.workload.get("placement")
        if type(placement) is not int or not 0 <= placement < len(PLACEMENTS):
            raise ValueError("multisite workload needs a valid placement")
        if case.fault != {"kind": backend.kind} or backend.kind not in allowed_faults:
            raise ValueError("invalid multisite fault")
        self.clients, self.services = PLACEMENTS[placement]
        self.replica = f"{self.services}-api"
        self.sender = f"{self.services}-catalog"
        self.receiver = f"{self.clients}-client1"
        self.primary = f"{self.services}-b1"
        self.backup = f"{self.services}-b2"
        self.ports: dict[str, int] = {}
        self.path_to_clients: dict[str, tuple[str, str, str]] = {}
        self.neighbors: dict[str, str] = {}
        self.asn = 0
        self.steered = False
        self.poisoned = False
        self.want_detour = backend.kind in (NETWORK_FAULT, COMBINED_FAULT)
        self.want_stall = backend.kind in (APPLICATION_FAULT, COMBINED_FAULT)
        self.destinations = tuple(
            backend.hosts[f"{self.clients}-client{index}"].address for index in (1, 2)
        )

    def prepare(self) -> None:
        """Set the WAN capacities and start the same traffic in every case."""
        for endpoints in self.backend.links:
            left, right = (endpoint.split(":") for endpoint in endpoints)
            for (node, interface), (peer, peer_interface) in ((left, right), (right, left)):
                if node.rsplit("-", 1)[0] == peer.rsplit("-", 1)[0]:
                    if node == self.primary and peer.startswith(f"{self.services}-s"):
                        self.neighbors[peer] = self._address(peer, peer_interface)
                    continue
                rate = CAPACITIES_MBPS[node.rsplit("-", 1)[1]]
                self.ports[f"{node}:{interface}"] = rate
                self.backend._ns(
                    node,
                    "tc",
                    "qdisc",
                    "replace",
                    "dev",
                    interface,
                    "root",
                    "tbf",
                    "rate",
                    f"{rate}mbit",
                    "burst",
                    "8kb",
                    "limit",
                    "96kb",
                )
                if node in (self.primary, self.backup) and peer.startswith(f"{self.clients}-"):
                    self.path_to_clients[node] = interface, peer, peer_interface
        raw = self.backend._docker(
            self.primary, "vtysh", "-c", "show bgp ipv4 unicast summary json"
        )
        self.asn = json.loads(raw)["as"]
        self._wait_for_path()
        destination = self.backend.hosts[self.receiver].address
        self.backend._docker(
            self.receiver, "python3", STREAM, "receive", destination, detached=True
        )
        for _ in range(30):
            sockets = self.backend._docker(self.receiver, "ss", "-H", "-lun")
            if f"{destination}:{BULK_PORT}" in sockets.split():
                break
            time.sleep(0.1)
        else:
            raise CommandError("multisite background receiver did not bind its socket")
        self.start_transfer(self.sender)

    def start_transfer(self, sender: str) -> None:
        """Start a background transfer to the shared receiver."""
        source = self.backend.hosts[sender].address
        destination = self.backend.hosts[self.receiver].address
        self.backend._docker(
            sender,
            "python3",
            STREAM,
            "send",
            source,
            destination,
            str(BIN_SECONDS),
            json.dumps(byte_schedule([1], BULK_MBPS)),
            detached=True,
        )
        for _ in range(30):
            if self.stream_running(sender):
                return
            time.sleep(0.1)
        raise CommandError("multisite background transfer did not start")

    def stream_running(self, sender: str | None = None) -> bool:
        """Confirm the background sender has not exited."""
        return (
            self.backend._docker(
                sender or self.sender,
                "sh",
                "-c",
                f'test -r {STREAM_PID} && kill -0 "$(cat {STREAM_PID})" && echo running || true',
            ).strip()
            == "running"
        )

    def _address(self, node: str, interface: str) -> str:
        data = json.loads(
            self.backend._ns(node, "ip", "-j", "-4", "addr", "show", "dev", interface)
        )
        return data[0]["addr_info"][0]["local"]

    def _wait_for_path(self) -> None:
        wanted = self.backup if self.steered else self.primary
        gateways = {
            spine: next(
                self._address(wanted, target.split(":")[1])
                for endpoints in self.backend.links
                for source, target in (endpoints, endpoints[::-1])
                if source.startswith(spine + ":") and target.startswith(wanted + ":")
            )
            for spine in self.neighbors
        }
        for _ in range(25):
            if all(
                json.loads(self.backend._ns(spine, "ip", "-j", "route", "get", destination))[0].get(
                    "gateway"
                )
                == gateway
                for spine, gateway in gateways.items()
                for destination in self.destinations
            ):
                return
            time.sleep(0.2)
        raise CommandError(f"the selected path toward {self.clients} did not converge via {wanted}")

    def _change_route(self, active: bool) -> None:
        if self.steered == active:
            return
        self.steered = active
        statements = []
        if active:
            for destination in self.destinations:
                prefix = destination.rsplit(".", 1)[0] + ".0/24"
                statements.append(f"ip prefix-list {PREFIX_LIST} permit {prefix}")
            statements += [
                f"route-map {POLICY} deny 10",
                f"match ip address prefix-list {PREFIX_LIST}",
                "exit",
                f"route-map {POLICY} permit 20",
                "exit",
            ]
        statements += [f"router bgp {self.asn}", "address-family ipv4 unicast"]
        for neighbor in self.neighbors.values():
            assignment = f"neighbor {neighbor} route-map {POLICY} out"
            statements.append(assignment if active else f"no {assignment}")
        argv = [argument for statement in statements for argument in ("-c", statement)]
        self.backend._docker(self.primary, "vtysh", "-c", "configure terminal", *argv)
        for neighbor in self.neighbors.values():
            self.backend._docker(
                self.primary, "vtysh", "-c", f"clear bgp ipv4 unicast {neighbor} soft out"
            )
        self._wait_for_path()

    def _change_rule(self, active: bool) -> None:
        if self.poisoned == active:
            return
        self.poisoned = active
        command = ("touch", CLASSIFICATION_RULE) if active else ("rm", "-f", CLASSIFICATION_RULE)
        self.backend._docker(self.replica, *command)
        if not active:
            self.backend._wait_http(self.replica, self.backend.hosts[self.replica].address, 8080)

    def _send_trigger(self) -> None:
        client = f"{self.services}-client1"
        batch = self.backend._batch(client, replicas=(self.replica,), count=WORKERS)
        for row in batch:
            row["user_agent"] = TRIGGER_USER_AGENT
        self.backend._request(client, batch)

    def inject(self) -> None:
        """Apply the selected changes after the healthy reference."""
        self._change_route(self.want_detour)
        self._change_rule(self.want_stall)
        self._send_trigger()

    def recover(self, *, measure: bool) -> None:
        """Measure each residual fault before restoring the healthy state."""
        if measure and self.want_detour and self.want_stall:
            self._change_route(False)
            self.backend._measure_phase("application_remaining")
            self._change_route(True)
            self._change_rule(False)
            self.backend._measure_phase("network_remaining")
        self._change_route(False)
        self._change_rule(False)

    def capture_routes(self) -> dict:
        """Read candidate and selected BGP routes for the historical device view."""
        return {
            node: bgp_routes(
                json.loads(self.backend._docker(node, "vtysh", "-c", "show bgp ipv4 unicast json"))
            )
            for node in sorted(self.backend.namespaces)
        }

    def worker_snapshot(self) -> dict:
        """Count ordinary application stages without returning requests or rules."""
        snapshots = {}
        for node in self.backend.replicas:
            raw = self.backend._docker(node, "cat", WORKER_LOG)
            counts = Counter(json.loads(line)["stage"] for line in raw.splitlines())
            entered = counts["classification_started"]
            classified = counts["classification_finished"]
            finished = counts["response_finished"]
            snapshots[node] = {
                "worker_capacity": WORKERS,
                "started": entered,
                "classified": classified,
                "completed": finished,
                "classifying": entered - classified,
            }
        return snapshots

    def _network_scope(self, row: dict) -> bool:
        return row["client"].startswith(f"{self.clients}-") and row["replica"].startswith(
            f"{self.services}-"
        )

    def _uses_path(self, row: dict, border: str) -> bool:
        interface, peer, peer_interface = self.path_to_clients[border]
        endpoints = {(border, interface, "Out"), (peer, peer_interface, "In")}
        return any(
            hit["leg"] == "return"
            and (hit["device"], hit["interface"], hit["direction"]) in endpoints
            for hit in row["path_observations"]
        )

    def validate(self, baseline, incident, recovery, *, phase: str) -> ValidationReport:
        """Verify performance, routes, worker state, and controls before grading."""
        from graynet.environments.fabric import missed, percentile95

        backend = self.backend
        spec = backend.case.validation
        reasons = []
        phases = [("baseline", False, False), (phase, self.want_detour, self.want_stall)]
        if recovery is not None:
            if self.want_detour and self.want_stall:
                phases += [
                    ("application_remaining", False, True),
                    ("network_remaining", True, False),
                ]
            phases.append(("recovery", False, False))
        for name, detour, stall in phases:
            data = backend.evidence["phases"][name]
            cohorts = {
                key: [] for key in ("network_only", "application_only", "overlap", "control")
            }
            for row in backend.rows(name):
                network = self._network_scope(row)
                application = row["replica"] == self.replica
                key = (
                    "overlap"
                    if network and application
                    else (
                        "network_only"
                        if network
                        else "application_only"
                        if application
                        else "control"
                    )
                )
                cohorts[key].append(row)
            rates = {
                key: sum(missed(row, backend.limit_ms) for row in rows) / len(rows)
                for key, rows in cohorts.items()
            }
            expected = {
                "network_only": detour,
                "application_only": stall,
                "overlap": detour or stall,
                "control": False,
            }
            for key, affected in expected.items():
                if affected and rates[key] < MIN_COHORT_MISS_FRACTION:
                    reasons.append(f"{name}:{key}:insufficient_service_impact")
                if not affected and rates[key] > spec.recovery_tolerance:
                    reasons.append(f"{name}:{key}:unexpected_service_impact")

            path, alternative = (
                (self.backup, self.primary) if detour else (self.primary, self.backup)
            )
            link = f"{path}:{self.path_to_clients[path][0]}"
            for window in data["windows"]:
                traffic = [
                    row
                    for row in window["requests"]
                    if self._network_scope(row) and row["replica"] != self.replica
                ]
                coverage = sum(self._uses_path(row, path) for row in traffic) / len(traffic)
                if coverage < MIN_PATH_COVERAGE or any(
                    self._uses_path(row, alternative) for row in traffic
                ):
                    reasons.append(f"{name}:unexpected_return_path")
                    break
                queue = window["queues"].get(link, {})
                workers = window["workers"][self.replica]
                if queue.get("bytes", 0) == 0 or bool(queue.get("drops", 0)) != detour:
                    reasons.append(f"{name}:queue_does_not_match_selected_path")
                    break
                if workers["classifying"] != (WORKERS if stall else 0):
                    reasons.append(f"{name}:worker_state_does_not_match_expected")
                    break
            fractions = data["miss_fractions"]
            violation = sum(value >= spec.threshold for value in fractions) >= (
                len(fractions) * spec.min_affected_fraction
            )
            if violation != (detour or stall):
                reasons.append(f"{name}:unexpected_service_state")
            data["impact"] = {
                "service_violation": violation,
                "cohort_miss_fraction": rates,
                "median_miss_fraction": statistics.median(fractions),
                "p95_ms": percentile95(
                    [row["latency_ms"] for rows in cohorts.values() for row in rows]
                ),
            }

        med_base, med_incident = statistics.median(baseline), statistics.median(incident)
        med_recovery = statistics.median(recovery) if recovery else None
        return ValidationReport(
            not reasons,
            tuple(reasons),
            med_base,
            med_incident,
            med_recovery,
            None,
            med_incident - med_base,
            None,
            abs(med_recovery - med_base) if med_recovery is not None else None,
        )

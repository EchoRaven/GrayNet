"""Verify selective forwarding gaps after endpoint routes are reannounced."""

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from graynet.environments.base import Phase
from graynet.environments.fabric import HTTP, FabricBackend, missed
from graynet.environments.fabric_capture import HTTP_HANDSHAKES, attach_paths, capture_packets
from graynet.environments.fabric_multisite import NETWORK, SITES, MultisiteIncident
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError
from graynet.scenarios.definitions import CaseDefinition

PROFILE = "programming"
FORWARD = "forward"
RETURN = "return"
FAULTS = {
    "none": (),
    "endpoint_forwarding_gap": (FORWARD,),
    "client_forwarding_gap": (RETURN,),
    "paired_forwarding_gaps": (FORWARD, RETURN),
}
DEADLINE_MS = 350
REQUESTS_PER_PAIR = 16
OBSERVER_REQUESTS = 8
MIN_GAP_EXAMPLES = 2
CATALOG_PORT = 8081


@dataclass(frozen=True)
class Endpoint:
    """One address announced by the access router attached to its host."""

    address: str
    node: str
    origin: str
    legacy: str

    @property
    def prefix(self) -> str:
        return f"{self.address}/32"


def is_programming_case(case: CaseDefinition) -> bool:
    """Identify cases that compare BGP routes with kernel forwarding."""
    return case.workload.get("profile") == PROFILE


class ProgrammingBackend(FabricBackend):
    """Measure request and reply failures separately on the shared fabric."""

    tcp_nodelay = True

    def __init__(self, case: CaseDefinition) -> None:
        if case.network != NETWORK:
            raise ValueError("forwarding update cases require the multisite fabric")
        super().__init__(case)
        self.limit_ms = DEADLINE_MS
        self.source_site, self.target_site = self.multisite.clients, self.multisite.services
        observer_site = next(
            site for site in SITES if site not in (self.source_site, self.target_site)
        )
        self.client_node = f"{self.source_site}-client1"
        self.observer = f"{observer_site}-client1"
        self.service = f"{self.target_site}-catalog"
        self.new_service = self._endpoint(self.service, self.target_site, 91)
        self.new_client = self._endpoint(self.client_node, self.source_site, 92)
        sides = case.workload.get("spines", [1, 1])
        if (
            not isinstance(sides, list)
            or len(sides) != 2
            or any(type(side) is not int or side not in (1, 2) for side in sides)
        ):
            raise ValueError("forwarding update cases require two spine selections")
        self.programmers = {
            FORWARD: f"{self.source_site}-s{sides[0]}",
            RETURN: f"{self.target_site}-s{sides[1]}",
        }
        self.monitors = tuple(f"{site}-s{i}" for site in SITES for i in (1, 2))
        self.paused: set[str] = set()
        self.events: list[dict] = []
        self.evidence["route_events"] = self.events

    def _multisite_incident(self) -> MultisiteIncident:
        return MultisiteIncident(self, allowed_faults=frozenset(FAULTS))

    def _endpoint(self, node: str, site: str, space: int) -> Endpoint:
        host = self.hosts[node]
        return Endpoint(f"10.{space}.{SITES.index(site) + 1}.9", node, host.rack, host.address)

    def _bgp(self, node: str, *commands: str) -> dict:
        arguments = [arg for command in commands for arg in ("-c", command)]
        return json.loads(self._docker(node, "vtysh", "-d", "bgpd", *arguments, timeout=5))

    def _announce(self, endpoint: Endpoint, *, active: bool) -> None:
        asn = self._bgp(endpoint.origin, "show bgp ipv4 unicast summary json")["as"]
        operation = "network" if active else "no network"
        self._docker(
            endpoint.origin,
            "vtysh",
            "-c",
            "configure terminal",
            "-c",
            f"router bgp {asn}",
            "-c",
            "address-family ipv4 unicast",
            "-c",
            f"{operation} {endpoint.prefix}",
        )
        self.events.append(
            {
                "time": time.time(),
                "origin": endpoint.origin,
                "prefix": endpoint.prefix,
                "event": "announcement" if active else "withdrawal",
            }
        )

    def _routes(self, node: str, endpoint: Endpoint) -> dict:
        bgp = self._bgp(node, f"show bgp ipv4 unicast {endpoint.prefix} json")
        installed = json.loads(
            self._ns(node, "ip", "-j", "route", "show", "exact", endpoint.prefix)
        )
        return {
            "bgp": [
                {
                    "as_path": path["aspath"]["string"],
                    "selected": path.get("bestpath", {}).get("overall", False),
                    "next_hops": [hop["ip"] for hop in path.get("nexthops", ())],
                }
                for path in bgp.get("paths", ())
            ],
            "kernel": installed,
        }

    def _converge(
        self,
        endpoint: Endpoint,
        *,
        announced: bool,
        absent_at: tuple[str, ...] = (),
        retained_at: tuple[str, ...] = (),
    ) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            routes = {node: self._routes(node, endpoint) for node in self.monitors}
            if all(
                bool(routes[node]["bgp"]) == announced
                and bool(routes[node]["kernel"])
                == ((announced and node not in absent_at) or node in retained_at)
                for node in self.monitors
            ):
                return
            time.sleep(0.2)
        self.evidence["last_route_check"] = routes
        raise CommandError(f"forwarding tables did not converge for {endpoint.prefix}")

    def deploy(self, case: CaseDefinition) -> None:
        """Install both addresses, including routes that the baseline can use."""
        super().deploy(case)
        for endpoint in (self.new_client, self.new_service):
            self._docker(endpoint.node, "ip", "addr", "add", endpoint.prefix, "dev", "lo")
            self._ns(
                endpoint.origin, "ip", "route", "replace", endpoint.prefix, "via", endpoint.legacy
            )
        self._docker(
            self.service,
            "python3",
            HTTP,
            "serve",
            self.new_service.address,
            str(CATALOG_PORT),
            "--workers",
            "4",
            "--tcp-nodelay",
            detached=True,
        )
        self._wait_http(self.service, self.new_service.address, CATALOG_PORT)
        # Bound experimental addresses to the lab even when their specific routes are absent.
        for node in self.namespaces:
            for aggregate in ("10.91.0.0/16", "10.92.0.0/16"):
                self._ns(node, "ip", "route", "replace", "blackhole", aggregate)
        for endpoint in (self.new_client, self.new_service):
            self._announce(endpoint, active=True)
            self._converge(endpoint, announced=True)

    def _stop(self, node: str) -> None:
        self.paused.add(node)
        self._docker(
            node, "sh", "-ec", 'kill -STOP "$(pidof watchfrr)"; kill -STOP "$(pidof zebra)"'
        )

    def _resume(self, node: str) -> None:
        self._docker(
            node, "sh", "-ec", 'kill -CONT "$(pidof zebra)"; kill -CONT "$(pidof watchfrr)"'
        )
        self.paused.remove(node)

    def inject(self, case: CaseDefinition) -> None:
        """Readmit each route after withdrawing it from the measured forwarding tables."""
        active = FAULTS[self.kind]
        for leg, endpoint in ((FORWARD, self.new_service), (RETURN, self.new_client)):
            self._announce(endpoint, active=False)
            self._converge(endpoint, announced=False, retained_at=tuple(self.paused))
            if leg in active:
                self._stop(self.programmers[leg])
            self._announce(endpoint, active=True)
            self._converge(
                endpoint,
                announced=True,
                absent_at=(self.programmers[leg],) if leg in active else (),
            )

    def _batch_for(self, client: str, *, dual: bool) -> list[dict]:
        sources = (
            (self.new_client.legacy, self.new_client.address)
            if dual
            else (self.hosts[client].address,)
        )
        count = REQUESTS_PER_PAIR if dual else OBSERVER_REQUESTS
        rows = []
        for source in sources:
            for destination in (self.new_service.legacy, self.new_service.address):
                rows.extend(
                    {
                        **row,
                        "source": source,
                        "destination": destination,
                        "address_pair": f"{source} to {destination}",
                    }
                    for row in self._batch(client, replicas=(self.service,), count=count)
                )
        return rows

    def _window(self) -> dict:
        batches = {
            self.client_node: self._batch_for(self.client_node, dual=True),
            self.observer: self._batch_for(self.observer, dual=False),
        }
        captured_nodes = (
            *self.monitors,
            self.new_client.origin,
            self.new_service.origin,
            self.hosts[self.observer].rack,
        )
        with capture_packets(
            {node: self.namespaces[node] for node in captured_nodes}, HTTP_HANDSHAKES
        ) as captures:
            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                pending = [
                    pool.submit(self._request, node, batch) for node, batch in batches.items()
                ]
                rows = [row for task in pending for row in task.result()]
        attach_paths(rows, captures)
        return {"requests": rows, "captures": captures}

    def _routing_history(self) -> dict:
        return {
            node: {
                "routes": {
                    endpoint.prefix: self._routes(node, endpoint)
                    for endpoint in (self.new_client, self.new_service)
                },
                "peer_states": {
                    peer: row["state"]
                    for peer, row in self._bgp(node, "show bgp ipv4 unicast summary json")[
                        "peers"
                    ].items()
                },
                "forwarding_process": self._docker(
                    node,
                    "sh",
                    "-ec",
                    '''pid="$(pidof zebra)"; awk '/^State:/ {print $2}' "/proc/$pid/status"''',
                ).strip(),
            }
            for node in self.monitors
        }

    def _measure(self, phase: str) -> list[float]:
        routing = self._routing_history()
        windows = [self._window() for _ in range(self.case.validation.min_samples)]
        fractions = [
            sum(missed(row, DEADLINE_MS) for row in window["requests"]) / len(window["requests"])
            for window in windows
        ]
        self.evidence["phases"][phase] = {
            "windows": windows,
            "routing": routing,
            "replica_logs": {self.service: self._read_replica_log(self.service)},
            "impact": {
                "service_violation": all(
                    value >= self.case.validation.threshold for value in fractions
                )
            },
        }
        return fractions

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        """Capture repeated workloads after the routes converge."""
        return self._measure(phase)

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Record the start of the investigation without changing forwarding."""
        self.evidence["investigation"] = {"started_at": time.time()}

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Confirm the same routes and traffic behavior after diagnosis."""
        return self.validate(baseline, self._measure("agent_window"), phase="agent_window")

    def recover(self, case: CaseDefinition) -> None:
        """Resume forwarding updates, measuring the remaining gap separately."""
        if not self.paused:
            return
        forward, reverse = self.programmers[FORWARD], self.programmers[RETURN]
        if {forward, reverse} <= self.paused and "incident" in self.evidence["phases"]:
            self._resume(forward)
            self._converge(self.new_service, announced=True)
            self._measure("return_remains")
        for node in tuple(self.paused):
            self._resume(node)
        for endpoint in (self.new_client, self.new_service):
            self._converge(endpoint, announced=True)

    def _blocking_legs(self, row: dict, active: tuple[str, ...]) -> tuple[str, ...]:
        candidates = (
            (FORWARD, row["destination"] == self.new_service.address),
            (RETURN, row["source"] == self.new_client.address),
        )
        return tuple(
            leg
            for leg, selected in candidates
            if selected
            and leg in active
            and any(
                hit["device"] == self.programmers[leg]
                and hit["leg"] == leg
                and hit["direction"] == "In"
                for hit in row["path_observations"]
            )
            and not any(
                hit["device"] == self.programmers[leg]
                and hit["leg"] == leg
                and hit["direction"] == "Out"
                for hit in row["path_observations"]
            )
        )

    def _check_phase(self, name: str, active: tuple[str, ...]) -> set[str]:
        data = self.evidence["phases"][name]
        reasons = set()
        for node, state in data["routing"].items():
            if any(peer != "Established" for peer in state["peer_states"].values()):
                reasons.add(f"{name}:{node}:peer_not_established")
            paused = node in {self.programmers[leg] for leg in active}
            if (state["forwarding_process"] == "T") != paused:
                reasons.add(f"{name}:{node}:unexpected_forwarding_process")
            for leg, endpoint in ((FORWARD, self.new_service), (RETURN, self.new_client)):
                routes = state["routes"][endpoint.prefix]
                if not any(route["selected"] for route in routes["bgp"]) or bool(
                    routes["kernel"]
                ) == (leg in active and node == self.programmers[leg]):
                    reasons.add(f"{name}:{node}:{endpoint.prefix}:unexpected_route")
        isolated_pairs = {
            FORWARD: (self.new_client.legacy, self.new_service.address),
            RETURN: (self.new_client.address, self.new_service.legacy),
        }
        for window in data["windows"]:
            counts = dict.fromkeys(active, 0)
            comparisons = dict.fromkeys(active, 0)
            for row in window["requests"]:
                blocked = self._blocking_legs(row, active)
                if bool(blocked) != missed(row, DEADLINE_MS):
                    reasons.add(f"{name}:{row['address_pair']}:unexplained_outcome")
                pair = (row["source"], row["destination"])
                for leg in active:
                    if pair == isolated_pairs[leg]:
                        counts[leg] += leg in blocked
                        comparisons[leg] += not missed(row, DEADLINE_MS)
            if any(count < MIN_GAP_EXAMPLES for count in counts.values()):
                reasons.add(f"{name}:missing_directional_failures")
            if any(not count for count in comparisons.values()):
                reasons.add(f"{name}:missing_successful_comparisons")
        if data["impact"]["service_violation"] != bool(active):
            reasons.add(f"{name}:unexpected_service_impact")
        return reasons

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Admit only measured gaps, matched healthy traffic and observed recovery."""
        active = FAULTS[self.kind]
        reasons = self._check_phase("baseline", ()) | self._check_phase(phase, active)
        if recovery is not None:
            reasons |= self._check_phase("recovery", ())
            if active == (FORWARD, RETURN):
                reasons |= self._check_phase("return_remains", (RETURN,))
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

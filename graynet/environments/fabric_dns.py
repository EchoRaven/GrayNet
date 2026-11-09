"""Measure anycast DNS affected by a BGP route leak and a more specific hijack."""

import json
import re
import statistics
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_multisite import NETWORK, SITES
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

DNS_WORKLOAD = "dns_fabric"
BLOCK = "10.88.0.0/24"
MAIN = "10.88.0.53"
CONTROL = "10.88.0.54"
HOST_ROUTE = f"{MAIN}/32"
VIPS = (MAIN, CONTROL)
SCRIPT = "/opt/graynet/dns_workload.py"
INTERNET_ONLY = "INTERNET-OUT"
WITH_DNS = "EXCHANGE-OUT"
LEAK = "route_leak"
HIJACK = "host_hijack"
OVERLAP = "coupled_routes"
FAULTS = {"none", LEAK, HIJACK, OVERLAP}
DEADLINE_MS = 25
MIN_DETOUR_MS = 45
PACKET = re.compile(r"^(\d+\.\d+)\s+(eth\d+)\s+(In|Out)\s+IP\s+([\d.]+)\.(\d+) > ([\d.]+)\.(\d+):")


def _p95(values: list[float]) -> float | None:
    return (
        round(statistics.quantiles(values, n=20, method="inclusive")[-1], 2)
        if len(values) > 1
        else (values[0] if values else None)
    )


def attach_dns_paths(rows: list[dict], captures: dict[str, list[str]]) -> None:
    """Match DNS request and response headers to the observed test queries."""
    endpoints = {}
    for row in rows:
        forward = (row["source"], row["source_port"], row["destination"], 53)
        endpoints[forward] = row, "query"
        endpoints[(forward[2], 53, forward[0], forward[1])] = row, "response"
        row["path"] = []
    for device, records in captures.items():
        for record in records:
            if not (packet := PACKET.match(record)):
                continue
            stamp, port, direction, source, sport, destination, dport = packet.groups()
            if item := endpoints.get((source, int(sport), destination, int(dport))):
                row, leg = item
                row["path"].append(
                    {
                        "timestamp": float(stamp),
                        "router": device,
                        "interface": port,
                        "direction": direction,
                        "leg": leg,
                    }
                )
    for row in rows:
        row["path"].sort(key=lambda hit: hit["timestamp"])


class DnsFabricBackend(ContainerlabBackend):
    """Use live DNS and BGP to validate source dependent impact and recovery."""

    def __init__(self, case: CaseDefinition) -> None:
        self._initialize_lab(case)
        assert self.network.hosts is not None
        self.hosts = self.network.hosts
        self.placement = case.workload.get("placement")
        self.kind = case.fault["kind"]
        if (
            case.network != NETWORK
            or type(self.placement) is not int
            or not 0 <= self.placement < len(SITES)
            or self.kind not in FAULTS
            or case.fault != {"kind": self.kind}
            or case.validation.metric != "request_miss_fraction"
            or not 3 <= case.validation.min_samples <= 5
        ):
            raise ValueError("invalid anycast DNS case")
        self.ingress, self.transit, self.origin = (
            *SITES[self.placement :],
            *SITES[: self.placement],
        )
        self.clients = tuple(f"{site}-client{i}" for site in SITES for i in (1, 2))
        self.namespaces: dict[str, str] = {}
        self.neighbors = self._neighbor_addresses()
        self.asn: dict[str, int] = {}
        self.leak = self.hijack = False
        self.sequence = 0
        self.probes = 0

    def _neighbor_addresses(self) -> dict[tuple[str, str], tuple[str, str]]:
        topology = self.network.topology["topology"]
        addresses = {}
        for node, settings in topology["nodes"].items():
            for command in settings["exec"]:
                if match := re.fullmatch(r"ip addr add ([\d.]+)/\d+ dev (eth\d+)", command):
                    addresses[(node, match[2])] = match[1]
        peers = {}
        for row in topology["links"]:
            left, right = (endpoint.split(":") for endpoint in row["endpoints"])
            for (node, interface), (peer, peer_interface) in ((left, right), (right, left)):
                peers[(node, peer)] = interface, addresses[(peer, peer_interface)]
        return peers

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """BGP state persists until the evaluator restores it."""

    def _ns(self, node: str, *command: str) -> str:
        return run_process(["nsenter", "-t", self.namespaces[node], "-n", *command]).stdout

    def _vtysh(self, node: str, *commands: str) -> str:
        arguments = [arg for statement in commands for arg in ("-c", statement)]
        return self._docker(node, "vtysh", *arguments)

    def _bgp(self, node: str, *commands: str) -> str:
        return self._vtysh(
            node,
            "configure terminal",
            f"router bgp {self.asn[node]}",
            "address-family ipv4 unicast",
            *commands,
        )

    def _export(self, node: str, peer: str, policy: str) -> None:
        _, neighbor = self.neighbors[(node, peer)]
        self._bgp(node, f"neighbor {neighbor} route-map {policy} out")
        self._vtysh(node, f"clear bgp ipv4 unicast {neighbor} soft out")

    def _prefer(self, node: str, peer: str, policy: str, via_as: int | None = None) -> None:
        _, neighbor = self.neighbors[(node, peer)]
        commands = ["configure terminal"]
        if via_as is not None:
            commands.append(f"bgp as-path access-list TRANSIT-PATH permit _{via_as}_")
        commands.extend(
            [f"route-map {policy} permit 5", "match ip address prefix-list RESOLVER-NET"]
        )
        if via_as is not None:
            commands.append("match as-path TRANSIT-PATH")
        commands.extend(
            ["set local-preference 220", "exit", f"route-map {policy} permit 30", "exit"]
        )
        self._vtysh(node, *commands)
        self._bgp(node, f"neighbor {neighbor} route-map {policy} in")

    def _internet(self) -> None:
        for node, peer in self.neighbors:
            if node not in self.asn or peer not in self.asn or node[:3] == peer[:3]:
                continue
            interface, _ = self.neighbors[(node, peer)]
            self._ns(
                node, "tc", "qdisc", "replace", "dev", interface, "root", "netem", "delay", "27ms"
            )
            self._vtysh(
                node,
                "configure terminal",
                f"ip prefix-list RESOLVER-NET permit {BLOCK}",
                f"ip prefix-list RESOLVER-SPACE permit {BLOCK} le 32",
                f"route-map {INTERNET_ONLY} deny 10",
                "match ip address prefix-list RESOLVER-SPACE",
                "exit",
                f"route-map {INTERNET_ONLY} permit 20",
                "exit",
                f"route-map {WITH_DNS} permit 5",
                "match ip address prefix-list RESOLVER-NET",
                "exit",
                f"route-map {WITH_DNS} deny 10",
                "match ip address prefix-list RESOLVER-SPACE",
                "exit",
                f"route-map {WITH_DNS} permit 20",
                "exit",
            )
            exchange = node == f"{self.origin}-b1" and peer == f"{self.transit}-b1"
            self._export(node, peer, WITH_DNS if exchange else INTERNET_ONLY)
        transit_as = self.asn[f"{self.transit}-b1"]
        for node, peer, policy, required_as in (
            (f"{self.transit}-b1", f"{self.origin}-b1", "PEER-IN", None),
            (f"{self.ingress}-b1", f"{self.transit}-b1", "PROVIDER-IN", None),
            (f"{self.ingress}-s1", f"{self.ingress}-b1", "PREFER-PRIMARY", transit_as),
            (f"{self.ingress}-l1", f"{self.ingress}-s1", "SPINE-IN", None),
        ):
            self._vtysh(node, "configure terminal", f"ip prefix-list RESOLVER-NET permit {BLOCK}")
            self._prefer(node, peer, policy, required_as)

    def deploy(self, case: CaseDefinition) -> None:
        """Deploy the fabric and start the same DNS replicas in all variants."""
        self._deploy_lab(case)
        self._wait_for_routing()
        for node in sorted(self.network.policy.routers):
            self.namespaces[node] = run_process(
                ["docker", "inspect", "--format", "{{.State.Pid}}", self._container(node)]
            ).stdout.strip()
            self.asn[node] = json.loads(self._vtysh(node, "show bgp ipv4 unicast summary json"))[
                "as"
            ]
        self.evidence["placement"] = self.placement
        self._internet()
        for site in SITES:
            server, leaf = f"{site}-catalog", f"{site}-l2"
            for address in VIPS:
                self._docker(server, "ip", "addr", "add", f"{address}/32", "dev", "lo")
                self._docker(server, "python3", SCRIPT, "serve", address, detached=True)
            self._ns(leaf, "ip", "route", "replace", BLOCK, "via", self.hosts[server].address)
            self._bgp(leaf, f"network {BLOCK}")
        self._converge()

    def _lookup(self, node: str, address: str) -> dict:
        try:
            return json.loads(self._ns(node, "ip", "-j", "route", "get", address))[0]
        except CommandError:
            routes = self._specific(node, f"{address}/32")
            if len(routes) != 1 or routes[0].get("type") != "blackhole":
                raise
            return routes[0]

    def _specific(self, node: str, prefix: str) -> list[dict]:
        return json.loads(self._ns(node, "ip", "-j", "route", "show", "exact", prefix))

    def _converge(self) -> None:
        spine = f"{self.ingress}-s1"
        peer = f"{self.ingress}-b1" if self.leak else f"{self.ingress}-l2"
        interface, _ = self.neighbors[(spine, peer)]
        for _ in range(80):
            try:
                if (
                    self._lookup(spine, MAIN)["dev"] == interface
                    and all(
                        bool(self._specific(f"{self.transit}-l{i}", HOST_ROUTE)) == self.hijack
                        for i in (1, 2)
                    )
                    and all(
                        not self._specific(f"{site}-l1", HOST_ROUTE)
                        for site in (self.ingress, self.origin)
                    )
                ):
                    return
            except (CommandError, IndexError, KeyError):
                pass
            time.sleep(0.15)
        raise CommandError("the DNS paths did not converge")

    def _set_leak(self, enabled: bool) -> None:
        if self.leak == enabled:
            return
        self.leak = enabled
        self._export(
            f"{self.transit}-b1", f"{self.ingress}-b1", WITH_DNS if enabled else INTERNET_ONLY
        )

    def _set_hijack(self, enabled: bool) -> None:
        if self.hijack == enabled:
            return
        self.hijack = enabled
        router = f"{self.transit}-b2"
        if enabled:
            self._ns(router, "ip", "route", "replace", "blackhole", HOST_ROUTE)
            self._bgp(router, f"network {HOST_ROUTE}")
        else:
            self._bgp(router, f"no network {HOST_ROUTE}")
            self._ns(router, "ip", "route", "del", "blackhole", HOST_ROUTE)

    def inject(self, case: CaseDefinition) -> None:
        """Preserve an earlier observation before adding the second route change."""
        self._set_hijack(self.kind in (HIJACK, OVERLAP))
        self._measure("earlier")
        self._set_leak(self.kind in (LEAK, OVERLAP))

    def _query(self, client: str, address: str, count: int, first_port: int) -> list[dict]:
        source = self.hosts[client].address
        raw = self._docker(
            client, "python3", SCRIPT, "query", source, address, str(count), str(first_port)
        )
        rows = json.loads(raw)
        if len(rows) != count:
            raise CommandError("DNS workload returned an incomplete sample")
        return [
            {
                **row,
                "id": f"dns-{row['source_port']}",
                "client": client,
                "source": source,
                "destination": address,
            }
            for row in rows
        ]

    def _requests(self, groups: list[tuple[str, str]], count: int) -> tuple[list[dict], dict]:
        with capture_packets(self.namespaces, "ip and udp port 53") as captures:
            with ThreadPoolExecutor(max_workers=len(groups)) as executor:
                pending = []
                for client, address in groups:
                    start = 20000 + self.sequence
                    self.sequence += count
                    pending.append(executor.submit(self._query, client, address, count, start))
                rows = [row for request in pending for row in request.result()]
        attach_dns_paths(rows, captures)
        return rows, captures

    def _routing(self) -> dict:
        return {
            node: {
                "forwarding": {address: self._lookup(node, address) for address in VIPS},
                "prefixes": {
                    prefix: json.loads(self._vtysh(node, f"show bgp ipv4 unicast {prefix} json"))
                    for prefix in (BLOCK, HOST_ROUTE)
                },
            }
            for node in self.namespaces
        }

    def _measure(self, phase: str) -> list[float]:
        self._converge()
        windows = []
        groups = [(client, address) for client in self.clients for address in VIPS]
        for _ in range(self.case.validation.min_samples):
            rows, captures = self._requests(groups, 5)
            windows.append({"requests": rows, "captures": captures})
        fractions = [
            sum(self._missed(row) for row in window["requests"]) / len(window["requests"])
            for window in windows
        ]
        self.evidence["phases"][phase] = {
            "windows": windows,
            "routing": self._routing(),
            "impact": {
                "service_violation": all(f >= self.case.validation.threshold for f in fractions)
            },
        }
        return fractions

    def measure(self, case: CaseDefinition, phase: Phase) -> Sequence[float]:
        """Read the same client and resolver pairs at every phase."""
        return self._measure(phase)

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Leave the admitted routes active during investigation."""
        self.evidence["investigation_started"] = time.time()

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Verify the same route state and impact after the agent finishes."""
        return self.validate(baseline, self._measure("agent_window"), phase="agent_window")

    def recover(self, case: CaseDefinition) -> None:
        """Withdraw each announcement independently and then restore both paths."""
        if self.leak and self.hijack and "incident" in self.evidence["phases"]:
            self._set_leak(False)
            self._measure("hijack_remaining")
            self._set_leak(True)
            self._set_hijack(False)
            self._measure("leak_remaining")
        self._set_leak(False)
        self._set_hijack(False)

    def teardown(self, case: CaseDefinition) -> None:
        """Remove the owned lab and both test address assignments."""
        if self.owned:
            self._destroy_lab(case)

    def probe(self, client: str, address: str, count: int) -> list[dict]:
        """Observe fresh DNS requests without changing any route."""
        if self.probes >= 8:
            raise ValueError("DNS probe budget exhausted")
        self.probes += 1
        rows, _ = self._requests([(client, address)], count)
        self.evidence.setdefault("probes", []).extend(rows)
        return rows

    @staticmethod
    def _missed(row: dict) -> bool:
        return row["status"] != "ok" or row["latency_ms"] > DEADLINE_MS

    def _expected(self, row: dict, leak: bool, hijack: bool) -> str:
        diverted = leak and row["client"] == f"{self.ingress}-client1"
        if (
            hijack
            and row["destination"] == MAIN
            and (diverted or row["client"].startswith(f"{self.transit}-"))
        ):
            return "timeout"
        return "detour" if diverted else "healthy"

    def _verified(self, row: dict, expected: str) -> bool:
        if expected == "timeout":
            terminal = f"{self.transit}-b2"
            return (
                row["status"] == "timeout"
                and any(
                    hop["router"] == terminal and hop["direction"] == "In" and hop["leg"] == "query"
                    for hop in row["path"]
                )
                and not any(hop["leg"] == "response" for hop in row["path"])
            )
        if expected == "detour":
            return (
                row["status"] == "ok"
                and row["latency_ms"] >= MIN_DETOUR_MS
                and any(
                    hop["router"] == f"{self.origin}-l2" and hop["leg"] == "query"
                    for hop in row["path"]
                )
            )
        return not self._missed(row) and any(hop["leg"] == "response" for hop in row["path"])

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Require correct per-pair outcomes and measured forwarding paths."""
        leak, hijack = self.kind in (LEAK, OVERLAP), self.kind in (HIJACK, OVERLAP)
        phases = [("baseline", False, False), ("earlier", False, hijack), (phase, leak, hijack)]
        if recovery is not None:
            if self.kind == OVERLAP:
                phases.extend([("hijack_remaining", False, True), ("leak_remaining", True, False)])
            phases.append(("recovery", False, False))
        reasons = set()
        for name, detour, blackhole in phases:
            data = self.evidence["phases"][name]
            if data["impact"]["service_violation"] != (detour or blackhole):
                reasons.add(f"{name}:unexpected_service_state")
            for window in data["windows"]:
                groups = {}
                for row in window["requests"]:
                    expected = self._expected(row, detour, blackhole)
                    groups.setdefault((row["client"], row["destination"]), []).append(
                        self._verified(row, expected)
                    )
                for (client, address), results in groups.items():
                    if sum(results) < len(results) - 1:
                        reasons.add(f"{name}:{client}/{address}:unexpected_query_outcome")
        base, during = statistics.median(baseline), statistics.median(incident)
        after = statistics.median(recovery) if recovery else None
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

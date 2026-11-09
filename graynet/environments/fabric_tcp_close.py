"""Measure new connections that reuse the tuple of an older TCP socket."""

import json
import re
import statistics
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_multisite import NETWORK, PLACEMENTS, SITES
from graynet.evaluation.validation import ValidationReport
from graynet.paths import REPOSITORY_ROOT
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

WORKLOAD = "tcp_close_fabric"
WORKLOAD_SOURCE = REPOSITORY_ROOT / "environments/multisite_tcp_close/workload.py"
FAULTS = {
    "none": (False, False),
    "blocked_tcp_recovery": (True, True),
}
COMPARISONS = {"stale": (True, False), "filter": (False, True)}
PORT = 8092
DEADLINE_MS = 2700
GATEWAY_LINK = "reuse-egress"
WORKER_LINK = "reuse-uplink"
GATEWAY_IP = "10.254.91.1"
WORKER_IP = "10.254.91.2"
WORKER_TABLE = "91"
FILTER_TABLE = "graynet_tcp_close"
FIRST_PORT = 41000
REUSED_PER_WINDOW = 4
PACKET = re.compile(
    r"^(\d+\.\d+)\s+(\S+)\s+(In|Out)\s+IP\s+"
    r"([\d.]+)\.(\d+) > ([\d.]+)\.(\d+): Flags \[([^]]+)\](.*)$"
)
SEQUENCE = re.compile(r"\bseq (\d+)")
ACK = re.compile(r"\back (\d+)")


def tcp_packets(captures: dict[str, list[str]]) -> list[dict]:
    """Extract tuples, flags and absolute TCP sequence numbers from packet headers."""
    records = []
    for device, lines in captures.items():
        for line in lines:
            if not (match := PACKET.match(line)):
                continue
            stamp, interface, direction, source, sport, dest, dport, flags, detail = match.groups()
            seq, ack = SEQUENCE.search(detail), ACK.search(detail)
            records.append(
                {
                    "time": float(stamp),
                    "device": device,
                    "interface": interface,
                    "direction": direction,
                    "source": source,
                    "source_port": int(sport),
                    "destination": dest,
                    "destination_port": int(dport),
                    "flags": flags,
                    "sequence": int(seq[1]) if seq else None,
                    "ack": int(ack[1]) if ack else None,
                }
            )
    return sorted(records, key=lambda row: row["time"])


def misses(row: dict) -> bool:
    """Count an unsuccessful or late HTTP response."""
    return row["status"] != "ok" or row["latency_ms"] > DEADLINE_MS


class TcpCloseBackend(ContainerlabBackend):
    """Exercise a port handoff while the service keeps the older socket."""

    def __init__(self, case: CaseDefinition) -> None:
        self._initialize_lab(case)
        placement = case.workload.get("placement")
        reuse_count = case.workload.get("reuse_count", REUSED_PER_WINDOW)
        kind = case.fault.get("kind")
        comparison = case.fault.get("comparison")
        valid_comparison = kind == "none" and comparison in COMPARISONS
        if (
            case.network != NETWORK
            or type(placement) is not int
            or not 0 <= placement < len(PLACEMENTS)
            or type(reuse_count) is not int
            or not 2 <= reuse_count <= 5
            or kind not in FAULTS
            or case.fault
            != ({"kind": kind, "comparison": comparison} if valid_comparison else {"kind": kind})
            or case.validation.metric != "request_miss_fraction"
            or not 3 <= case.validation.min_samples <= 5
        ):
            raise ValueError("invalid TCP close case")
        source, target = PLACEMENTS[placement]
        observer = next(site for site in SITES if site not in (source, target))
        self.previous = f"{source}-client1"
        self.current = f"{source}-client2"
        self.service = f"{target}-api"
        self.alternate = f"{observer}-api"
        self.observers = (f"{target}-client1", f"{observer}-client1")
        assert self.network.hosts is not None
        self.hosts = self.network.hosts
        self.service_leaf = self.hosts[self.service].rack
        self.gateway_leaf = self.hosts[self.previous].rack
        self.address = f"10.83.{SITES.index(source) + 1}1.10"
        self.private_ports: set[int] = set()
        self.flags = COMPARISONS[comparison] if valid_comparison else FAULTS[kind]
        self.active = False
        self.handoff = False
        self.next_port = FIRST_PORT + 1000 * placement
        self.reuse_count = reuse_count
        self.namespaces: dict[str, str] = {}
        self.collectors = (
            self.previous,
            self.current,
            self.service,
            self.alternate,
            self.service_leaf,
            self.gateway_leaf,
            *(f"{site}-{role}" for site in (source, target) for role in ("s1", "s2", "b1", "b2")),
        )
        self.workload_code = WORKLOAD_SOURCE.read_text(encoding="utf-8")

    def _ns(self, node: str, *args: str) -> str:
        return run_process(["nsenter", "-t", self.namespaces[node], "-n", *args], timeout=10).stdout

    def _program(self, node: str, *args: str, detached: bool = False) -> str:
        return self._docker(node, "python3", "-c", self.workload_code, *args, detached=detached)

    def deploy(self, case: CaseDefinition) -> None:
        """Attach the two client workers to the gateway and start the replicas."""
        self._deploy_lab(case, extra_sources=(WORKLOAD_SOURCE,))
        self._wait_for_routing()
        nodes = (*self.collectors, *self.observers)
        pids = run_process(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Pid}}",
                *(self._container(node) for node in nodes),
            ],
            timeout=15,
        ).stdout.splitlines()
        if any(not pid.isdecimal() or int(pid) <= 0 for pid in pids):
            raise CommandError("missing TCP observation namespace")
        self.namespaces = dict(zip(nodes, pids, strict=True))
        self._ns(
            self.previous,
            "ip",
            "link",
            "add",
            GATEWAY_LINK,
            "type",
            "veth",
            "peer",
            "name",
            WORKER_LINK,
            "netns",
            self.namespaces[self.current],
        )
        self._ns(self.previous, "sysctl", "-qw", "net.ipv4.ip_forward=1")
        # Look up the current route for the alias instead of reusing the earlier socket route.
        self._ns(self.previous, "sysctl", "-qw", "net.ipv4.tcp_early_demux=0")
        for node, interface, address in (
            (self.previous, GATEWAY_LINK, GATEWAY_IP),
            (self.current, WORKER_LINK, WORKER_IP),
        ):
            self._ns(node, "ip", "addr", "add", f"{address}/30", "dev", interface)
            self._ns(node, "ip", "link", "set", interface, "up")
        alias = f"{self.address}/32"
        self._ns(self.current, "ip", "addr", "add", alias, "dev", "lo")
        self._ns(self.current, "ip", "rule", "add", "from", alias, "lookup", WORKER_TABLE)
        self._ns(
            self.current,
            "ip",
            "route",
            "add",
            "default",
            "via",
            GATEWAY_IP,
            "dev",
            WORKER_LINK,
            "table",
            WORKER_TABLE,
        )
        self._ns(self.previous, "ip", "addr", "add", alias, "dev", "lo")
        self._ns(
            self.gateway_leaf, "ip", "route", "add", alias, "via", self.hosts[self.previous].address
        )
        for node in (self.previous, self.service_leaf):
            self._ns(node, "nft", "add", "table", "inet", FILTER_TABLE)
            self._ns(
                node,
                "nft",
                "add",
                "chain",
                "inet",
                FILTER_TABLE,
                "forward",
                "{ type filter hook forward priority 0; policy accept; }",
            )
        for node in (self.service, self.alternate):
            self._program(node, "serve", self.hosts[node].address, str(PORT), detached=True)
            for _ in range(15):
                if self._ns(node, "ss", "-ltnH", "sport", "=", f":{PORT}").strip():
                    break
                time.sleep(0.1)
            else:
                raise CommandError(f"TCP service did not start on {node}")

    def _handoff(self, active: bool) -> None:
        if self.handoff == active:
            return
        alias = f"{self.address}/32"
        if active:
            self._ns(self.previous, "ip", "addr", "del", alias, "dev", "lo")
            self._ns(
                self.previous,
                "ip",
                "route",
                "replace",
                alias,
                "via",
                WORKER_IP,
                "dev",
                GATEWAY_LINK,
            )
        else:
            self._ns(
                self.previous, "ip", "route", "del", alias, "via", WORKER_IP, "dev", GATEWAY_LINK
            )
            self._ns(self.previous, "ip", "addr", "add", alias, "dev", "lo")
        self.handoff = active

    def _set_filters(self, ports: list[int], *, hold_fin: bool, filter_ack: bool) -> None:
        for node in (self.previous, self.service_leaf):
            self._ns(node, "nft", "flush", "chain", "inet", FILTER_TABLE, "forward")
        port_set = "{ " + ", ".join(str(port) for port in ports) + " }"
        prefix = ("nft", "add", "rule", "inet", FILTER_TABLE, "forward")
        service_address = self.hosts[self.service].address
        if hold_fin:
            self._ns(
                self.service_leaf,
                *prefix,
                "ip",
                "saddr",
                self.address,
                "ip",
                "daddr",
                service_address,
                "tcp",
                "sport",
                port_set,
                "tcp",
                "dport",
                str(PORT),
                "tcp",
                "flags",
                "&",
                "fin",
                "==",
                "fin",
                "counter",
                "drop",
            )
        if filter_ack:
            self._ns(
                self.previous,
                *prefix,
                "oifname",
                GATEWAY_LINK,
                "ip",
                "saddr",
                service_address,
                "ip",
                "daddr",
                self.address,
                "tcp",
                "sport",
                str(PORT),
                "tcp",
                "dport",
                port_set,
                "tcp",
                "flags",
                "&",
                "(syn | fin | rst | psh | ack)",
                "==",
                "ack",
                "counter",
                "drop",
            )

    def _rows(self, node: str, replica: str, ports: list[int]) -> list[dict]:
        source = self.address if node in (self.previous, self.current) else self.hosts[node].address
        return [
            {
                "id": f"{node}/{replica}/{port}",
                "client": node,
                "replica": replica,
                "source": source,
                "source_port": port,
                "destination": self.hosts[replica].address,
                "port": PORT,
            }
            for port in ports
        ]

    def _requests(self, rows: list[dict]) -> list[dict]:
        batches = defaultdict(list)
        for row in rows:
            batches[row["client"]].append(row)

        def send(node, batch):
            mode = "previous" if node == self.previous else "requests"
            return json.loads(self._program(node, mode, json.dumps(batch)))

        with ThreadPoolExecutor(max_workers=len(batches)) as pool:
            jobs = [pool.submit(send, node, batch) for node, batch in batches.items()]
            return [row for job in jobs for row in job.result()]

    def _sockets(self) -> dict[str, list[dict]]:
        by_replica = {}
        for replica in (self.service, self.alternate):
            output = self._ns(replica, "ss", "-tanH", "sport", "=", f":{PORT}")
            by_replica[replica] = [
                {"state": state, "local": local, "peer": peer}
                for line in output.splitlines()
                if len(fields := line.split()) == 5
                for state, _, _, local, peer in (fields,)
            ]
        return by_replica

    def _capture(self):
        return capture_packets(
            {node: self.namespaces[node] for node in self.collectors},
            f"ip and tcp and port {PORT}",
            absolute_sequences=True,
        )

    def _window(self) -> dict:
        size = self.reuse_count
        reused = list(range(self.next_port, self.next_port + size))
        fresh = list(range(self.next_port + size, self.next_port + 2 * size))
        self.next_port += 2 * size
        self.private_ports = set(reused)
        self._handoff(False)
        hold_fin, filter_ack = self.flags if self.active else FAULTS["none"]
        self._set_filters(reused, hold_fin=hold_fin, filter_ack=filter_ack)
        with self._capture() as captures:
            previous = self._requests(self._rows(self.previous, self.service, reused))
            sockets = self._sockets()
            self._handoff(True)
            requests = self._requests(
                [
                    *self._rows(self.current, self.service, [*reused, *fresh]),
                    *self._rows(self.current, self.alternate, reused),
                    *(
                        row
                        for node in self.observers
                        for replica in (self.service, self.alternate)
                        for row in self._rows(node, replica, fresh[:1])
                    ),
                ]
            )
        return {
            "previous": previous,
            "requests": requests,
            "sockets": sockets,
            "packets": tcp_packets(captures),
            "captures": captures,
            "reused_ports": reused,
        }

    def _measure(self, phase: str) -> list[float]:
        windows = [self._window() for _ in range(self.case.validation.min_samples)]
        fractions = [
            sum(map(misses, window["requests"])) / len(window["requests"]) for window in windows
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
        """Repeat the port handoff under the same request schedule."""
        return self._measure(phase)

    def inject(self, case: CaseDefinition) -> None:
        """Enable the selected close and return-path conditions."""
        self.active = True

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """No timers need to be extended to repeat a handoff after diagnosis."""

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Record when the investigator received the measured incident."""
        self.evidence["investigation"] = {"started_at": time.time()}

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Verify the same service outcome after diagnosis."""
        return self.validate(baseline, self._measure("agent_window"), phase="agent_window")

    def recover(self, case: CaseDefinition) -> None:
        """Allow a reset to reach the old socket before measuring healthy traffic."""
        if not self.active:
            return
        self.active = False
        if self.flags == (True, True) and "incident" in self.evidence["phases"]:
            with self._capture() as captures:
                ports = sorted(self.private_ports)
                self._set_filters(ports, hold_fin=True, filter_ack=False)
                recovered = self._requests(self._rows(self.current, self.service, ports))
            self.evidence["same_port_recovery"] = {
                "requests": recovered,
                "packets": tcp_packets(captures),
            }
        self._set_filters([], hold_fin=False, filter_ack=False)

    def _check_phase(self, phase: str, flags: tuple[bool, bool]) -> set[str]:
        reasons = set()
        held, blocked = flags
        data = self.evidence["phases"][phase]
        if data["impact"]["service_violation"] != (held and blocked):
            reasons.add(f"{phase}:unexpected_service_impact")
        for window in data["windows"]:
            if any(map(misses, window["previous"])):
                reasons.add(f"{phase}:earlier_connection_did_not_work")
            for row in window["requests"]:
                port = row["source_port"]
                reused = (
                    row["client"] == self.current
                    and row["replica"] == self.service
                    and port in window["reused_ports"]
                )
                if misses(row) != (held and blocked and reused):
                    reasons.add(f"{phase}:unexpected_request_outcome")
                if not reused:
                    continue
                retained = any(
                    socket["state"] == "FIN-WAIT-2" and socket["peer"] == f"{self.address}:{port}"
                    for socket in window["sockets"][self.service]
                )
                if retained != held:
                    reasons.add(f"{phase}:unexpected_earlier_socket_state")
                if held and not self._observed_incomplete_close(window, row):
                    reasons.add(f"{phase}:missing_close_packet_evidence")
                if held and not self._observed_challenge(window, row, blocked=blocked):
                    reasons.add(f"{phase}:missing_challenge_ack_evidence")
        return reasons

    def _observed_incomplete_close(self, window: dict, row: dict) -> bool:
        directions = {
            packet["direction"]
            for packet in window["packets"]
            if packet["device"] == self.service_leaf
            and packet["time"] < row["start"]
            and (packet["source"], packet["source_port"], packet["destination"])
            == (row["source"], row["source_port"], row["destination"])
            and "F" in packet["flags"]
        }
        return directions == {"In"}

    def _observed_challenge(self, window: dict, row: dict, *, blocked: bool) -> bool:
        forward, reverse = [], []
        for packet in window["packets"]:
            if not row["start"] <= packet["time"] <= row["end"]:
                continue
            endpoints = packet["source"], packet["destination"]
            if (
                endpoints == (row["source"], row["destination"])
                and packet["source_port"] == row["source_port"]
            ):
                forward.append(packet)
            if (
                endpoints == (row["destination"], row["source"])
                and packet["destination_port"] == row["source_port"]
            ):
                reverse.append(packet)
        syn = next(
            (
                packet
                for packet in forward
                if packet["device"] == self.service
                and packet["flags"] == "S"
                and packet["sequence"] is not None
            ),
            None,
        )
        if syn is None:
            return False
        first_syn_ack = next(
            (packet["time"] for packet in reverse if packet["flags"] == "S."), row["end"]
        )
        ack = [
            packet
            for packet in reverse
            if packet["flags"] == "."
            and syn["time"] <= packet["time"] < first_syn_ack
            and packet["ack"] is not None
            and packet["ack"] != (syn["sequence"] + 1) % (2**32)
        ]
        reached_gateway = any(
            packet["device"] == self.previous and packet["direction"] == "In" for packet in ack
        )
        received = any(packet["device"] == self.current for packet in ack)
        reset = any(
            packet["device"] == self.service
            and "R" in packet["flags"]
            and packet["time"] < first_syn_ack
            for packet in forward
        )
        return reached_gateway and received != blocked and reset != blocked

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Require scoped misses, older sockets, and recovery after allowing the ACK."""
        reasons = self._check_phase("baseline", FAULTS["none"]) | self._check_phase(
            phase, self.flags
        )
        if recovery is not None:
            reasons |= self._check_phase("recovery", FAULTS["none"])
            if self.flags == (True, True):
                attempt = self.evidence["same_port_recovery"]
                if any(
                    misses(row) or not self._observed_challenge(attempt, row, blocked=False)
                    for row in attempt["requests"]
                ):
                    reasons.add("recovery:missing_successful_reset_on_reused_ports")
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
        """Remove only this run's containers and their network namespaces."""
        if self.owned:
            self._destroy_lab(case)

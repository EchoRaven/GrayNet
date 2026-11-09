"""Measure incomplete translation state after a change in a TCP forward path."""

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_multisite import NETWORK, PLACEMENTS, SITES
from graynet.environments.fabric_tcp_close import misses, tcp_packets
from graynet.evaluation.validation import ValidationReport
from graynet.paths import REPOSITORY_ROOT
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

WORKLOAD = "tcp_nat_fabric"
SOURCE = REPOSITORY_ROOT / "environments/multisite_tcp_nat/workload.py"
PORT = 8093
TABLE = "graynet_nat"
MARK = "92"
LAN = "tenant-lan"
UPLOAD_BYTES = 512
BASELINE = "symmetric"
PERMISSIVE = "permissive"
UNTRANSLATED = "untranslated"
DISCARDED = "discarded"
MIXED = "mixed"
IMPACT = {UNTRANSLATED: "reset", DISCARDED: "timeout"}
FAULT_MODES = (*IMPACT, MIXED)


class TcpNatBackend(ContainerlabBackend):
    """Run the same API traffic through two Linux destination translators."""

    def __init__(self, case: CaseDefinition) -> None:
        self._initialize_lab(case)
        placement = case.workload.get("placement")
        handoffs = case.workload.get("handoffs", 1)
        drop_index = case.workload.get("drop_index", 1)
        fault = case.fault.get("kind")
        comparison = case.fault.get("comparison")
        expected = {
            "untranslated_tcp_reply": UNTRANSLATED,
            "discarded_tcp_reply": DISCARDED,
            "mixed_tcp_replies": MIXED,
            "none": PERMISSIVE if comparison == "permissive" else BASELINE,
        }
        if (
            case.network != NETWORK
            or type(placement) is not int
            or not 0 <= placement < len(PLACEMENTS)
            or type(handoffs) is not int
            or handoffs not in (1, 2)
            or type(drop_index) is not int
            or drop_index not in (0, 1)
            or (fault == "mixed_tcp_replies" and handoffs != 2)
            or fault not in expected
            or case.fault
            != (
                {"kind": fault, "comparison": comparison}
                if fault == "none" and comparison == "permissive"
                else {"kind": fault}
            )
            or case.validation.metric != "request_miss_fraction"
            or not 3 <= case.validation.min_samples <= 5
        ):
            raise ValueError("invalid TCP translation case")
        client_site, replica_site = PLACEMENTS[placement]
        other = next(site for site in SITES if site not in (client_site, replica_site))
        self.worker = f"{client_site}-client1"
        self.observers = (f"{replica_site}-client1", f"{other}-client1")
        self.clients = (self.worker, *self.observers)
        self.replicas = (f"{replica_site}-api", f"{other}-api")
        self.handoffs = self.replicas[:handoffs]
        self.dropped_replica = self.replicas[drop_index]
        self.translators = (f"{client_site}-api", f"{client_site}-catalog")
        assert self.network.hosts is not None
        self.hosts = self.network.hosts
        self.leaf = self.hosts[self.worker].rack
        site_number = SITES.index(client_site) + 1
        self.address = f"10.83.{site_number}1.10"
        self.virtual = {
            node: f"198.18.{site_number}.{80 + index}" for index, node in enumerate(self.replicas)
        }
        self.collectors = (*self.clients, *self.replicas, *self.translators, self.leaf)
        self.namespaces: dict[str, str] = {}
        self.code = SOURCE.read_text(encoding="utf-8")
        self.mode = BASELINE
        self.incident_mode = expected[fault]
        self.next_port = 37500 + 1000 * placement

    def _ns(self, node: str, *args: str) -> str:
        return run_process(["nsenter", "-t", self.namespaces[node], "-n", *args], timeout=10).stdout

    def _program(self, node: str, *args: str, detached: bool = False) -> str:
        return self._docker(node, "python3", "-c", self.code, *args, detached=detached)

    def deploy(self, case: CaseDefinition) -> None:
        """Attach the worker to two translators and start the API replicas."""
        self._deploy_lab(case, extra_sources=(SOURCE,))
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
        if any(not pid.isdecimal() or int(pid) <= 0 for pid in pids):
            raise CommandError("missing TCP translation observation namespace")
        self.namespaces = dict(zip(self.collectors, pids, strict=True))
        alias = f"{self.address}/32"
        self._ns(self.worker, "ip", "addr", "add", alias, "dev", "lo")
        self._ns(self.worker, "ip", "rule", "add", "fwmark", MARK, "lookup", MARK)
        self._ns(
            self.leaf, "ip", "route", "add", alias, "via", self.hosts[self.translators[0]].address
        )
        for index, node in enumerate(self.translators):
            self._connect_translator(node, index, alias)
        self._set_mode(BASELINE)
        for node in self.replicas:
            self._program(node, "serve", self.hosts[node].address, str(PORT), detached=True)
            for _ in range(15):
                if self._ns(node, "ss", "-ltnH", "sport", "=", f":{PORT}").strip():
                    break
                time.sleep(0.1)
            else:
                raise CommandError(f"TCP service did not start on {node}")

    def _connect_translator(self, node: str, index: int, alias: str) -> None:
        interface = f"service-lan{index}"
        gateway, worker = (f"10.254.{92 + index}.{host}" for host in (1, 2))
        self._ns(
            self.worker,
            "ip",
            "link",
            "add",
            interface,
            "type",
            "veth",
            "peer",
            "name",
            LAN,
            "netns",
            self.namespaces[node],
        )
        self._ns(node, "sysctl", "-qw", "net.ipv4.ip_forward=1", "net.ipv4.conf.all.rp_filter=0")
        self._ns(node, "ip", "addr", "add", f"{gateway}/30", "dev", LAN)
        self._ns(node, "ip", "link", "set", LAN, "up")
        self._ns(node, "ip", "route", "add", alias, "via", worker, "dev", LAN)
        self._ns(self.worker, "ip", "addr", "add", f"{worker}/30", "dev", interface)
        self._ns(self.worker, "ip", "link", "set", interface, "up")
        self._ns(
            self.worker,
            "sysctl",
            "-qw",
            "net.ipv4.conf.all.rp_filter=0",
            f"net.ipv4.conf.{interface}.rp_filter=0",
        )
        self._ns(node, "nft", "add", "table", "ip", TABLE)
        self._ns(
            node,
            "nft",
            "add",
            "chain",
            "ip",
            TABLE,
            "translate",
            "{ type nat hook prerouting priority dstnat; policy accept; }",
        )
        self._ns(
            node,
            "nft",
            "add",
            "chain",
            "ip",
            TABLE,
            "observe",
            "{ type filter hook forward priority filter; policy accept; }",
        )
        self._ns(
            node,
            "nft",
            "add",
            "chain",
            "ip",
            TABLE,
            "measure",
            "{ type filter hook forward priority -10; policy accept; }",
        )
        for replica, virtual in self.virtual.items():
            route_table = ("table", MARK) if index else ()
            self._ns(
                self.worker,
                "ip",
                "route",
                "add",
                f"{virtual}/32",
                "via",
                gateway,
                "dev",
                interface,
                "onlink",
                *route_table,
            )
            self._ns(
                node,
                "nft",
                "add",
                "rule",
                "ip",
                TABLE,
                "translate",
                "iifname",
                LAN,
                "ip",
                "daddr",
                virtual,
                "tcp",
                "dport",
                str(PORT),
                "dnat",
                "to",
                self.hosts[replica].address,
            )

    def _set_mode(self, mode: str) -> None:
        primary = self.translators[0]
        liberal = int(mode == PERMISSIVE)
        self._ns(primary, "sysctl", "-qw", f"net.netfilter.nf_conntrack_tcp_be_liberal={liberal}")
        self._ns(primary, "nft", "flush", "chain", "ip", TABLE, "observe")
        if mode in (DISCARDED, MIXED):
            source = (
                ("ip", "saddr", self.hosts[self.dropped_replica].address) if mode == MIXED else ()
            )
            self._ns(
                primary,
                "nft",
                "add",
                "rule",
                "ip",
                TABLE,
                "observe",
                "oifname",
                LAN,
                *source,
                "ct",
                "state",
                "invalid",
                "tcp",
                "sport",
                str(PORT),
                "drop",
            )
        self.mode = mode

    def _rows(self, client: str) -> list[dict]:
        rows = []
        for replica in self.replicas:
            for method in ("GET", "POST"):
                for _ in range(2 if client == self.worker else 1):
                    self.next_port += 1
                    rows.append(
                        {
                            "id": f"{client}/{self.next_port}",
                            "client": client,
                            "replica": replica,
                            "source": self.address
                            if client == self.worker
                            else self.hosts[client].address,
                            "source_port": self.next_port,
                            "destination": self.virtual[replica]
                            if client == self.worker
                            else self.hosts[replica].address,
                            "port": PORT,
                            "method": method,
                            "switch_path": self.mode != BASELINE
                            and client == self.worker
                            and replica in self.handoffs
                            and method == "POST",
                        }
                    )
        return rows

    def _window(self) -> dict:
        def send(client, rows):
            return json.loads(self._program(client, "requests", json.dumps(rows)))

        batches = {client: self._rows(client) for client in self.clients}
        ports = "{ " + ", ".join(str(row["source_port"]) for row in batches[self.worker]) + " }"
        for node in self.translators:
            self._ns(node, "nft", "flush", "chain", "ip", TABLE, "measure")
            self._ns(
                node,
                "nft",
                "add",
                "rule",
                "ip",
                TABLE,
                "measure",
                "oifname",
                LAN,
                "ip",
                "daddr",
                self.address,
                "tcp",
                "sport",
                str(PORT),
                "tcp",
                "dport",
                ports,
                "ct",
                "state",
                "invalid",
                "counter",
            )
        with capture_packets(
            self.namespaces, f"ip and tcp and port {PORT}", absolute_sequences=True
        ) as captures:
            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                jobs = [pool.submit(send, client, rows) for client, rows in batches.items()]
                requests = [row for job in jobs for row in job.result()]
        return {
            "requests": requests,
            "previous": [],
            "packets": tcp_packets(captures),
            "captures": captures,
            "invalid_replies": {node: self._invalid_replies(node) for node in self.translators},
        }

    def _invalid_replies(self, node: str) -> int:
        counters = json.loads(self._ns(node, "nft", "-j", "list", "chain", "ip", TABLE, "measure"))
        return sum(
            expression["counter"]["packets"]
            for record in counters["nftables"]
            for expression in record.get("rule", {}).get("expr", ())
            if "counter" in expression
        )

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
        """Measure the same traffic before, during, and after the incident."""
        return self._measure(phase)

    def inject(self, case: CaseDefinition) -> None:
        """Apply the case's routing and translation behavior."""
        self._set_mode(self.incident_mode)

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """The route change can be reproduced after the investigation."""

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Record when the investigator received the observations."""
        self.evidence["investigation"] = {"started_at": time.time()}

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Confirm the same effect after diagnosis."""
        return self.validate(baseline, self._measure("agent_window"), phase="agent_window")

    def recover(self, case: CaseDefinition) -> None:
        """Check recovery with the forward path change still in place."""
        if self.mode in FAULT_MODES and "incident" in self.evidence["phases"]:
            self._set_mode(PERMISSIVE)
            self._measure("translation_recovered")
        if self.mode != BASELINE:
            self._set_mode(BASELINE)

    def _trace_matches(self, window: dict, row: dict, mode: str) -> bool:
        client, virtual, port = row["source"], row["destination"], row["source_port"]
        primary, backup = self.translators
        replica = self.hosts[row["replica"]].address
        packets = [
            packet
            for packet in window["packets"]
            if packet["source_port"] == port or packet["destination_port"] == port
        ]
        upload = next(
            (
                p
                for p in packets
                if p["device"] == backup
                and p["direction"] == "In"
                and p["source"] == client
                and p["destination"] == virtual
                and "P" in p["flags"]
            ),
            None,
        )
        if mode == BASELINE:
            return upload is None
        if upload is None or upload["sequence"] is None:
            return False
        initial = any(
            p["device"] == primary
            and p["direction"] == "In"
            and p["destination"] == virtual
            and p["flags"] == "S"
            for p in packets
        )
        ack = (upload["sequence"] + UPLOAD_BYTES) % (2**32)
        saw_reply = any(
            p["device"] == primary
            and p["direction"] == "In"
            and p["source"] == replica
            and p["ack"] == ack
            for p in packets
        )
        at_client = {
            p["source"]
            for p in packets
            if p["device"] == self.worker and p["direction"] == "In" and p["ack"] == ack
        }
        reset = any(
            p["device"] == row["replica"]
            and p["direction"] == "In"
            and p["source"] == client
            and "R" in p["flags"]
            and p["sequence"] == ack
            for p in packets
        )
        expected = {PERMISSIVE: {virtual}, UNTRANSLATED: {replica}, DISCARDED: set()}[mode]
        return initial and saw_reply and at_client == expected and reset == (mode == UNTRANSLATED)

    def _check_phase(self, phase: str, mode: str) -> set[str]:
        reasons = set()
        data = self.evidence["phases"][phase]
        if data["impact"]["service_violation"] != (mode in FAULT_MODES):
            reasons.add(f"{phase}:unexpected_service_impact")
        for window in data["windows"]:
            if (window["invalid_replies"][self.translators[0]] > 0) != (mode in FAULT_MODES):
                reasons.add(f"{phase}:unexpected_translation_counters")
            for row in window["requests"]:
                targeted = (
                    row["client"] == self.worker
                    and row["replica"] in self.handoffs
                    and row["method"] == "POST"
                )
                observed_mode = mode
                if mode == MIXED:
                    observed_mode = (
                        DISCARDED if row["replica"] == self.dropped_replica else UNTRANSLATED
                    )
                if targeted and not self._trace_matches(window, row, observed_mode):
                    reasons.add(f"{phase}:missing_translation_path_evidence")
                expected = IMPACT.get(observed_mode, "ok") if targeted else "ok"
                if row["status"] != expected or misses(row) != (expected != "ok"):
                    reasons.add(f"{phase}:unexpected_request_outcome")
        return reasons

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Require the observed path change, translation result, and API impact."""
        reasons = self._check_phase("baseline", BASELINE) | self._check_phase(
            phase, self.incident_mode
        )
        if recovery is not None:
            reasons |= self._check_phase("recovery", BASELINE)
            if self.incident_mode in FAULT_MODES:
                reasons |= self._check_phase("translation_recovered", PERMISSIVE)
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
        """Remove only the containers owned by this run."""
        if self.owned:
            self._destroy_lab(case)

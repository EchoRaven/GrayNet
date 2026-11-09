"""Measure service impact that outlasts a temporary network partition."""

import json
import statistics
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.fabric_multisite import NETWORK, PLACEMENTS, SITES
from graynet.environments.replica_cluster import IMAGE, ReplicaCluster, wait_for
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

WORKLOAD = "replica_fabric"
PROMOTION = "replica_promotion"
FENCED = "replica_promotion_read_fence"
MIXED = "replica_promotion_mixed_reads"
STALE_READ_CASES = (PROMOTION, MIXED)
WAN_DELAY_MS = 18
COMMIT_BUDGET_MS = 20
STATEMENTS_PER_GROUP = 3
READ = "read"
COMMIT = "commit"
OPERATIONS = (READ, COMMIT)
CREATE_METADATA = """
CREATE TABLE metadata (version integer NOT NULL);
INSERT INTO metadata VALUES (1);
CREATE TABLE requests (id bigint GENERATED ALWAYS AS IDENTITY, frontend text);
"""


class ReplicaFabricBackend(ContainerlabBackend):
    """Verify SQL freshness and commit latency alongside transport recovery."""

    def __init__(self, case: CaseDefinition) -> None:
        self._initialize_lab(case)
        self.placement = case.workload.get("placement")
        self.kind = case.fault.get("kind")
        if (
            case.network != NETWORK
            or type(self.placement) is not int
            or not 0 <= self.placement < len(PLACEMENTS)
            or self.kind not in ("none", PROMOTION, FENCED, MIXED)
            or case.fault != {"kind": self.kind}
            or case.validation.metric != "request_miss_fraction"
            or not 3 <= case.validation.min_samples <= 5
        ):
            raise ValueError("invalid PostgreSQL fabric case")
        self.home, self.backup = PLACEMENTS[self.placement]
        self.witness = next(site for site in SITES if site not in (self.home, self.backup))
        self.clients = {site: f"{site}-client1" for site in SITES}
        self.databases = {site: f"{site}-api" for site in SITES}
        self.writer = self.home
        self.readers = self._regional_readers()
        self.version = 1
        self.commit_limits: dict[str, float] = {}
        self.disabled: list[tuple[str, str]] = []
        self.events: list[dict] = []
        assert self.network.hosts is not None
        addresses = {node: self.network.hosts[node].address for node in self.databases.values()}
        self.cluster = ReplicaCluster(self._container, addresses)
        self.wan = [
            endpoint
            for link in self.network.topology["topology"]["links"]
            if len({name[:3] for name in link["endpoints"]}) == 2
            for endpoint in link["endpoints"]
        ]
        self.evidence["operations"] = self.events
        self.evidence["database_logs"] = {}

    def _event(self, event: str, **details) -> None:
        self.events.append({"time": time.time(), "event": event, **details})

    def _regional_readers(self) -> dict[str, tuple[str, ...]]:
        return {site: (node,) * STATEMENTS_PER_GROUP for site, node in self.databases.items()}

    def _read_pool(self, site: str, targets: tuple[str, ...]) -> None:
        self.readers[site] = targets
        self._event(
            "read_pool_change", frontend=self.clients[site], targets=list(dict.fromkeys(targets))
        )

    def _link_state(self) -> dict[str, bool]:
        states = {}
        for endpoint in self.wan:
            node, port = endpoint.split(":")
            link = json.loads(self._docker(node, "ip", "-j", "link", "show", "dev", port))[0]
            states[endpoint] = "LOWER_UP" in link["flags"]
        return states

    def _transport(self) -> dict[str, dict[str, bool]]:
        return {
            client: {
                database: self.cluster.reachable(client, database)
                for database in self.databases.values()
            }
            for client in self.clients.values()
        }

    def _probe_all(self) -> dict | None:
        probes = self._transport()
        return probes if all(result for row in probes.values() for result in row.values()) else None

    def _observe_network(self, phase: str, probes: dict) -> None:
        self.evidence.setdefault("transport", {})[phase] = {
            "observed_at": time.time(),
            "interfaces": self._link_state(),
            "database_reachable": probes,
        }

    def deploy(self, case: CaseDefinition) -> None:
        """Start the same services, data and WAN paths for all variants."""
        self._deploy_lab(case)
        self._wait_for_routing()
        image = json.loads(run_process(["docker", "image", "inspect", IMAGE]).stdout)[0]
        self.evidence["images"][IMAGE] = {
            key: image.get(key) for key in ("Id", "RepoDigests", "Architecture")
        }
        for endpoint in self.wan:
            node, port = endpoint.split(":")
            self._docker(
                node,
                "tc",
                "qdisc",
                "replace",
                "dev",
                port,
                "root",
                "netem",
                "delay",
                f"{WAN_DELAY_MS}ms",
            )
        for node in self.clients.values():
            self.cluster.start_client(node)
        primary = self.databases[self.home]
        self.cluster.start_database(primary)
        self.cluster.sql(primary, primary, CREATE_METADATA)
        for site in (self.backup, self.witness):
            self.cluster.start_database(self.databases[site], leader=primary)
        self._observe_network(
            "baseline", wait_for(self._probe_all, "initial data paths unavailable")
        )
        self._event("publication_ack", database=primary, version=self.version)

    def _publish(self, site: str, version: int) -> None:
        node = self.databases[site]
        returned = self.cluster.sql(
            node, node, f"UPDATE metadata SET version = {version} RETURNING version"
        )
        if returned.splitlines()[0] != str(version):
            raise CommandError(f"publication at {node} did not return its version")
        self.version = version
        self._event("publication_ack", database=node, version=version)

    def _restore_links(self) -> None:
        while self.disabled:
            node, port = self.disabled[-1]
            self._docker(node, "ip", "link", "set", "dev", port, "up")
            self.disabled.pop()

    def _streaming(self, site: str, writer: str) -> dict | None:
        record = self.cluster.snapshot(self.databases[site])
        address = self.cluster.addresses[self.databases[writer]]
        if (
            record["role"] == "replica"
            and record["wal_source"] == address
            and record["version"] == self.version
        ):
            return record
        return None

    def inject(self, case: CaseDefinition) -> None:
        """Isolate the original writer briefly, then verify restored forwarding."""
        primary = self.databases[self.home]
        last_commit = self.cluster.snapshot(primary)["commit_lsn"]
        for site in (self.backup, self.witness):
            wait_for(
                lambda site=site: self.cluster.replayed(self.databases[site], last_commit),
                f"{site} did not replay the baseline writes",
            )
        for endpoint in self.wan:
            if endpoint[:3] == self.home:
                node, port = endpoint.split(":")
                self.disabled.append((node, port))
                self._docker(node, "ip", "link", "set", "dev", port, "down")
        self._event("link_state_change", site=self.home, state="down")
        probes = self._transport()
        self._observe_network("partition", probes)
        voters = (self.clients[self.backup], self.clients[self.witness])
        backup = self.databases[self.backup]
        if any(probes[node][primary] or not probes[node][backup] for node in voters):
            raise CommandError("the database connectivity split did not materialize")
        self._publish(self.home, 2)
        if self.kind != "none":
            if self.cluster.snapshot(backup)["version"] != 1:
                raise CommandError("the unreplicated publication crossed the partition")
            self.cluster.promote(backup)
            self.writer = self.backup
            self._event("writer_lease", database=backup, observed_by=list(voters))
            self._publish(self.backup, 3)
            # Redirect the surviving replica before it can replay from the old writer again.
            self.cluster.redirect_replica(self.databases[self.witness], self.writer_node)
            wait_for(
                lambda: self._streaming(self.witness, self.writer),
                f"{self.witness} did not catch up to the promoted writer",
            )
        self._restore_links()
        self._event("link_state_change", site=self.home, state="up")
        self._wait_for_routing()
        self._observe_network("incident", wait_for(self._probe_all, "data paths did not recover"))
        for site in (self.backup, self.witness):
            if site != self.writer:
                wait_for(
                    lambda site=site: self._streaming(site, self.writer), f"{site} did not catch up"
                )
        if self.kind in (FENCED, MIXED):
            witness = self.databases[self.witness]
            self._read_pool(self.home, (witness,) * STATEMENTS_PER_GROUP)
        if self.kind == MIXED:
            self._read_pool(self.witness, (witness,) * (STATEMENTS_PER_GROUP - 1) + (primary,))

    @property
    def writer_node(self) -> str:
        return self.databases[self.writer]

    def _query(self, site: str, operation: str) -> list[dict]:
        source = self.clients[site]
        targets = (
            self.readers[site] if operation == READ else (self.writer_node,) * STATEMENTS_PER_GROUP
        )
        statement = (
            "SELECT version || '|' || host(inet_server_addr()) FROM metadata"
            if operation == READ
            else f"INSERT INTO requests(frontend) VALUES ('{site}') RETURNING host(inet_server_addr())"
        )
        rows = []
        for target, count in Counter(targets).items():
            for value, elapsed in self.cluster.workload(source, target, statement, count):
                if operation == READ:
                    version, value = value.split("|")
                else:
                    version = None
                if value != self.cluster.addresses[target]:
                    raise CommandError(f"{source} returned an unexpected database address")
                rows.append(
                    {
                        "client": source,
                        "operation": operation,
                        "database": target,
                        "address": value,
                        "latency_ms": elapsed,
                        "version": int(version) if version is not None else None,
                    }
                )
        return rows

    def _miss(self, row: dict, version: int) -> bool:
        if row["operation"] == READ:
            return row["version"] != version
        return row["latency_ms"] > self.commit_limits[row["client"]]

    def _measure(self, phase: str) -> list[float]:
        # Start each phase with the same writes before sampling steady service.
        warmup = self._query(self.writer, COMMIT)
        windows = []
        for index in range(self.case.validation.min_samples):
            with ThreadPoolExecutor(max_workers=len(SITES)) as pool:
                tasks = [pool.submit(self._query, site, op) for site in SITES for op in OPERATIONS]
                rows = [row for task in tasks for row in task.result()]
            windows.append({"window": index + 1, "requests": rows})
        if phase == "baseline":
            for client in self.clients.values():
                commits = [
                    row["latency_ms"]
                    for window in windows
                    for row in window["requests"]
                    if row["client"] == client and row["operation"] == COMMIT
                ]
                self.commit_limits[client] = round(statistics.median(commits) + COMMIT_BUDGET_MS, 2)
        fractions = []
        for window in windows:
            rows = window["requests"]
            for row in rows:
                row["missed"] = self._miss(row, self.version)
            fractions.append(sum(row["missed"] for row in rows) / len(rows))
        self.evidence["phases"][phase] = {
            "windows": windows,
            "warmup": warmup,
            "impact": {
                "service_violation": all(
                    value >= self.case.validation.threshold for value in fractions
                ),
                "last_acknowledged_version": self.version,
                "commit_limits_ms": self.commit_limits.copy(),
            },
            "databases": {node: self.cluster.snapshot(node) for node in self.databases.values()},
        }
        return fractions

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        """Record repeated, completed operations and observed database state."""
        return self._measure(phase)

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """The database and network state remain active until recovery."""

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Record when the operator starts the investigation."""
        self.evidence["investigation"] = {"started_at": time.time()}

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Verify the same database and service behavior after diagnosis."""
        self._observe_network(
            "agent_window", wait_for(self._probe_all, "data paths changed during diagnosis")
        )
        return self.validate(baseline, self._measure("agent_window"), phase="agent_window")

    def _remove_database(self, site: str) -> None:
        node = self.databases[site]
        self.evidence["database_logs"].setdefault(node, []).append(self.cluster.remove(node))

    def _start_follower(self, site: str, leader: str) -> None:
        node = self.databases[site]
        self.cluster.start_database(node, leader=self.databases[leader])
        wait_for(
            lambda: self._streaming(site, leader), f"{site} did not rejoin the active timeline"
        )

    def recover(self, case: CaseDefinition) -> None:
        """Rebuild the diverged node, then move the writer lease back."""
        self._restore_links()
        if self.writer == self.home:
            return
        old_writer = self.writer
        self._remove_database(self.home)
        self._start_follower(self.home, old_writer)
        # There are no concurrent application writers between measurement phases.
        old = self.cluster.snapshot(self.writer_node)["commit_lsn"]
        for site in (self.home, self.witness):
            wait_for(
                lambda site=site: self.cluster.replayed(self.databases[site], old),
                f"{site} did not replay the complete write history",
            )
        self._remove_database(old_writer)
        self.cluster.promote(self.databases[self.home])
        self.writer = self.home
        self.cluster.redirect_replica(self.databases[self.witness], self.writer_node)
        self._start_follower(old_writer, self.home)
        wait_for(
            lambda: self._streaming(self.witness, self.home), "observer replica did not catch up"
        )
        self.readers = self._regional_readers()
        self._observe_network(
            "recovery", wait_for(self._probe_all, "recovered data paths unavailable")
        )

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Check complete transport recovery and separate service impact for each group."""
        phases = self.evidence["phases"]
        after = recovery is not None
        affected = {}
        if self.kind != "none":
            affected[self.clients[self.home], COMMIT] = STATEMENTS_PER_GROUP
        if self.kind == PROMOTION:
            affected[self.clients[self.home], READ] = STATEMENTS_PER_GROUP
        if self.kind == MIXED:
            affected[self.clients[self.witness], READ] = 1
        reasons = set()
        for name in ("baseline", phase, *(("recovery",) if after else ())):
            data = phases[name]
            expected = affected if name == phase else {}
            if data["impact"]["service_violation"] != bool(expected):
                reasons.add(f"{name}:unexpected_service_impact")
            for window in data["windows"]:
                for client in self.clients.values():
                    for operation in OPERATIONS:
                        rows = [
                            row
                            for row in window["requests"]
                            if row["client"] == client and row["operation"] == operation
                        ]
                        count = sum(row["missed"] for row in rows)
                        if count != expected.get((client, operation), 0):
                            reasons.add(f"{name}:{client}/{operation}:unexpected_outcome")
                        if operation == READ and any(
                            row["missed"]
                            and (
                                row["database"] != self.databases[self.home] or row["version"] != 2
                            )
                            for row in rows
                        ):
                            reasons.add(f"{name}:{client}:unexpected_stale_read_source")
        states = phases[phase]["databases"]
        old, new = states[self.databases[self.home]], states[self.databases[self.backup]]
        if not all(self.evidence["transport"][phase]["interfaces"].values()):
            reasons.add("wan_carrier_did_not_recover")
        if self.kind != "none":
            if (
                old["role"] != "primary"
                or new["role"] != "primary"
                or old["timeline"] == new["timeline"]
                or old["version"] != 2
                or new["version"] != 3
            ):
                reasons.add("missing_database_divergence")
        elif (
            old["role"] != "primary" or new["role"] != "replica" or old["version"] != new["version"]
        ):
            reasons.add("control_did_not_replicate")
        if after:
            recovered = list(phases["recovery"]["databases"].values())
            if (
                len({row["version"] for row in recovered}) != 1
                or sum(row["role"] == "primary" for row in recovered) != 1
            ):
                reasons.add("database_recovery_incomplete")
        first, current = statistics.median(baseline), statistics.median(incident)
        restored = statistics.median(recovery) if after else None
        return ValidationReport(
            not reasons,
            tuple(sorted(reasons)),
            first,
            current,
            restored,
            None,
            current - first,
            None,
            abs(restored - first) if restored is not None else None,
        )

    def teardown(self, case: CaseDefinition) -> None:
        """Remove database volumes and release the Containerlab topology."""
        errors = []
        try:
            for node in reversed(tuple(self.cluster.containers)):
                try:
                    self.evidence["database_logs"].setdefault(node, []).append(
                        self.cluster.remove(node)
                    )
                except CommandError as exc:
                    errors.append(str(exc))
        finally:
            if self.owned:
                self._destroy_lab(case)
        if errors:
            raise CommandError("; ".join(errors))

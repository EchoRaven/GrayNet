"""Compare cached negative DNS answers with fresh replies from a divergent authority."""

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from graynet.environments.base import Phase
from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.dns_resolver import IMAGE, ResolverLab, upstream_exchanges
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_multisite import NETWORK, PLACEMENTS, SITES
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError, run_process
from graynet.scenarios.definitions import CaseDefinition

WORKLOAD = "dns_cache_fabric"
SERVICE_ZONE = "svc.graynet.test."
STOCK_ZONE = "stock.graynet.test."
CATALOG = f"catalog.{SERVICE_ZONE}"
SEARCH = f"search.{SERVICE_ZONE}"
INVENTORY = f"inventory.{STOCK_ZONE}"
AUDIT = f"audit.{STOCK_ZONE}"
NAMES = (CATALOG, SEARCH, INVENTORY, AUDIT)
ZONES = (SERVICE_ZONE, STOCK_ZONE)
CACHE = "cache"
AUTHORITY = "authority"
FAULTS = {
    "none": (),
    "retained_negative_answer": (CACHE,),
    "incomplete_authority": (AUTHORITY,),
    "paired_negative_answers": (CACHE, AUTHORITY),
}
ADDRESS_TTL = 3
NEGATIVE_TTL = 900
DEADLINE_MS = 250
NS = "ns"


class DnsCacheBackend(ContainerlabBackend):
    """Verify where negative answers originated and what each repair changes."""

    faults = FAULTS
    image = IMAGE
    dnssec = False
    cached_causes = frozenset({CACHE})

    def __init__(self, case: CaseDefinition) -> None:
        self._initialize_lab(case)
        placement = case.workload.get("placement")
        self.layout = case.workload.get("layout")
        self.kind = case.fault.get("kind")
        if (
            case.network != NETWORK
            or type(placement) is not int
            or not 0 <= placement < len(PLACEMENTS)
            or self.layout not in ("split", "shared")
            or self.kind not in self.faults
            or case.fault != {"kind": self.kind}
            or case.validation.metric != "request_miss_fraction"
            or not 3 <= case.validation.min_samples <= 5
        ):
            raise ValueError("invalid DNS cache case")
        cache_site, primary_site = PLACEMENTS[placement]
        secondary_site = next(site for site in SITES if site not in (cache_site, primary_site))
        self.clients = {site: f"{site}-client1" for site in SITES}
        self.resolvers = {site: f"{site}-catalog" for site in SITES}
        self.primary = f"{primary_site}-api"
        self.secondary = f"{secondary_site}-api"
        self.authorities = (self.primary, self.secondary)
        self.cached_resolver = self.resolvers[cache_site]
        self.stock_clients = {self.resolvers[secondary_site]}
        if self.layout == "shared":
            self.stock_clients.add(self.cached_resolver)
        self.addresses = {
            CATALOG: "10.83.14.2",
            SEARCH: "10.83.24.2",
            INVENTORY: "10.83.34.2",
            AUDIT: "10.83.33.2",
        }
        assert self.network.hosts is not None
        hosts = self.network.hosts
        self.resolver_lab = ResolverLab(
            self._container,
            {node: hosts[node].address for node in (*self.authorities, *self.resolvers.values())},
            image=self.image,
            dnssec=self.dnssec,
        )
        self.collectors = {hosts[node].rack for node in self.resolvers.values()}
        self.namespaces: dict[str, str] = {}
        self.events: list[dict] = []
        self.evidence["zone_events"] = self.events
        self.evidence["resolver_logs"] = {}
        self.missing: set[tuple[str, str]] = set()
        self.primed = False

    @property
    def authority_nodes(self) -> tuple[str, ...]:
        """List the authoritative servers available to operators."""
        return self.authorities

    @property
    def observed_names(self) -> tuple[str, ...]:
        """List the names for which the tools can return observations."""
        return tuple(self.addresses)

    def _record(self, name: str) -> str:
        ttl = ADDRESS_TTL if name.endswith(SERVICE_ZONE) else 0
        return f"{name} {ttl} IN A {self.addresses[name]}"

    def _authority_config(self) -> str:
        records = []
        for zone, ttl in ((SERVICE_ZONE, NEGATIVE_TTL), (STOCK_ZONE, 0)):
            records.extend(
                (
                    f'local-zone: "{zone}" static',
                    f'local-data: "{zone} {ttl} IN SOA {NS}.{zone} hostmaster.{zone} 1 600 60 86400 {ttl}"',
                )
            )
        records.extend(f'local-data: "{self._record(name)}"' for name in NAMES)
        return "server:\n    " + "\n    ".join(records)

    def _resolver_config(self, node: str) -> str:
        addresses = self.resolver_lab.addresses
        inventory_authority = self.secondary if node in self.stock_clients else self.primary
        return f"""
server:
    local-zone: "{SERVICE_ZONE}" transparent
    local-zone: "{STOCK_ZONE}" transparent
forward-zone:
    name: "{SERVICE_ZONE}"
    forward-addr: {addresses[self.primary]}
forward-zone:
    name: "{STOCK_ZONE}"
    forward-addr: {addresses[inventory_authority]}
"""

    def deploy(self, case: CaseDefinition) -> None:
        """Start both authorities and all regional resolvers on the data plane."""
        self._deploy_lab(case)
        self._wait_for_routing()
        image = json.loads(
            run_process(["docker", "image", "inspect", self.image], timeout=15).stdout
        )[0]
        self.evidence["images"][self.image] = {
            key: image.get(key) for key in ("Id", "RepoDigests", "Architecture")
        }
        self.evidence["dns_versions"] = run_process(
            ["docker", "run", "--rm", "--network", "none", self.image, "unbound", "-V"],
            timeout=10,
        ).stdout.splitlines()[0]
        for node in sorted(self.collectors):
            self.namespaces[node] = run_process(
                ["docker", "inspect", "--format", "{{.State.Pid}}", self._container(node)]
            ).stdout.strip()
        for client in self.clients.values():
            self.resolver_lab.start_client(client)
        self._start_dns_servers()

    def _start_dns_servers(self) -> None:
        for node in self.authorities:
            self.resolver_lab.start_server(node, self._authority_config())
        for node in self.resolvers.values():
            self.resolver_lab.start_server(node, self._resolver_config(node))

    def _publish(self, authority: str, name: str, *, present: bool) -> None:
        if present:
            self.resolver_lab.control(authority, "local_data", self._record(name))
            self.missing.discard((authority, name))
        else:
            self.resolver_lab.control(authority, "local_data_remove", name)
            self.missing.add((authority, name))
        self.events.append(
            {
                "time": time.time(),
                "authority": authority,
                "name": name,
                "change": "publish" if present else "withdraw",
            }
        )

    def _capture_filter(self) -> str:
        addresses = self.resolver_lab.addresses
        resolvers = " or ".join(f"host {addresses[node]}" for node in self.resolvers.values())
        authorities = " or ".join(f"host {addresses[node]}" for node in self.authority_nodes)
        return f"udp and port 53 and ({resolvers}) and ({authorities})"

    def inject(self, case: CaseDefinition) -> None:
        """Apply a transient omission and a separate authority divergence."""
        faults = self.faults[self.kind]
        for node in self.authorities:
            self._publish(node, SEARCH, present=True)
        if CACHE in faults:
            for node in self.authorities:
                self._publish(node, CATALOG, present=False)
        if AUTHORITY in faults:
            self._publish(self.secondary, INVENTORY, present=False)
        time.sleep(ADDRESS_TTL + 1)
        source = self.clients[self.cached_resolver[:3]]
        with capture_packets(self.namespaces, self._capture_filter()) as captures:
            row = self.resolver_lab.lookup(source, self.cached_resolver, CATALOG)
        upstream = upstream_exchanges(captures)
        self.evidence["refresh"] = {"client": row, "upstream": upstream, "captures": captures}
        if CACHE in faults:
            self.primed = True
            if row["rcode"] != "NXDOMAIN" or not any(
                event["name"] == CATALOG and event["rcode"] == "NXDOMAIN" for event in upstream
            ):
                raise CommandError("the resolver did not receive the negative answer")
            for node in self.authorities:
                self._publish(node, CATALOG, present=True)
        elif row["answers"] != [self.addresses[CATALOG]]:
            raise CommandError("the comparison resolver could not refresh its positive answer")

    def _lookups(self, requests: list[tuple[str, str, str]]) -> list[dict]:
        with ThreadPoolExecutor(max_workers=8) as pool:
            pending = [pool.submit(self.resolver_lab.lookup, *query) for query in requests]
            return [future.result() for future in pending]

    def _window(self) -> dict:
        attempts = [
            (self.clients[source], self.resolvers[site], name)
            for i, site in enumerate(SITES)
            for source in (site, SITES[(i + 1) % len(SITES)])
            for name in self.addresses
        ]
        started = time.time()
        with capture_packets(self.namespaces, self._capture_filter()) as captures:
            rows = self._lookups(attempts)
        for row in rows:
            row["missed"] = (
                row["rcode"] != "NOERROR"
                or row["answers"] != [self.addresses[row["name"]]]
                or row["latency_ms"] is None
                or row["latency_ms"] > DEADLINE_MS
            )
        return {
            "started_at": started,
            "ended_at": time.time(),
            "requests": rows,
            "upstream": upstream_exchanges(captures),
            "captures": captures,
        }

    def _direct_queries(self) -> list[tuple[str, str, str]]:
        client = self.clients[SITES[0]]
        return [(client, authority, name) for authority in self.authorities for name in NAMES]

    def _measure(self, phase: str) -> list[float]:
        direct = self._lookups(self._direct_queries())
        windows = [self._window() for _ in range(self.case.validation.min_samples)]
        fractions = [
            sum(row["missed"] for row in window["requests"]) / len(window["requests"])
            for window in windows
        ]
        self.evidence["phases"][phase] = {
            "direct": direct,
            "windows": windows,
            "impact": {
                "service_violation": all(f >= self.case.validation.threshold for f in fractions)
            },
        }
        return fractions

    def measure(self, case: CaseDefinition, phase: Phase) -> list[float]:
        """Compare repeated client results with direct authority observations."""
        return self._measure(phase)

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """The negative TTL is long enough for the configured investigation."""
        if timeout_seconds + 120 >= NEGATIVE_TTL:
            raise ValueError("investigation may outlast the recorded negative TTL")

    def start_agent_window(self, case: CaseDefinition) -> None:
        """Record the time at which the operator begins reading evidence."""
        self.evidence["investigation"] = {"started_at": time.time()}

    def finish_agent_window(
        self, case: CaseDefinition, baseline: tuple[float, ...]
    ) -> ValidationReport:
        """Verify DNS behavior again before removing the faults."""
        return self.validate(baseline, self._measure("agent_window"), phase="agent_window")

    def recover(self, case: CaseDefinition) -> None:
        """Restore the authority, then clear the separately retained negative answer."""
        for node, name in sorted(self.missing):
            self._publish(node, name, present=True)
        if self.primed:
            if self.kind == "paired_negative_answers" and "incident" in self.evidence["phases"]:
                self._measure("cache_remains")
            self.resolver_lab.control(self.cached_resolver, "flush", CATALOG)
            self.primed = False

    def _affected(self, faults: tuple[str, ...]) -> dict[tuple[str, str], str]:
        affected = {}
        if CACHE in faults:
            affected[self.cached_resolver, CATALOG] = CACHE
        if AUTHORITY in faults:
            affected.update({(node, INVENTORY): AUTHORITY for node in self.stock_clients})
        return affected

    def _check_phase(self, phase: str, faults: tuple[str, ...]) -> set[str]:
        data = self.evidence["phases"][phase]
        addresses = self.resolver_lab.addresses
        affected = self._affected(faults)
        reasons = set()
        for row in data["direct"]:
            negative = AUTHORITY in faults and (row["server"], row["name"]) == (
                self.secondary,
                INVENTORY,
            )
            if negative and row["rcode"] != "NXDOMAIN":
                reasons.add(f"{phase}:authority_not_divergent")
            if not negative and (
                row["rcode"] != "NOERROR" or row["answers"] != [self.addresses[row["name"]]]
            ):
                reasons.add(f"{phase}:unexpected_direct_answer")
        for window in data["windows"]:
            for row in window["requests"]:
                fault = affected.get((row["server"], row["name"]))
                if bool(fault) != row["missed"] or (fault and row["rcode"] != "NXDOMAIN"):
                    reasons.add(f"{phase}:{row['server']}:{row['name']}:unexpected_answer")
                if fault in self.cached_causes and not (row["soa_ttl"] or 0) > 0:
                    reasons.add(f"{phase}:missing_negative_ttl")
            exchanges = window["upstream"]
            for resolver in self.resolvers.values():
                if not any(row["resolver"] == addresses[resolver] for row in exchanges):
                    reasons.add(f"{phase}:{resolver}:missing_upstream_coverage")
            for (resolver, name), fault in affected.items():
                traffic = [
                    row
                    for row in exchanges
                    if row["resolver"] == addresses[resolver] and row["name"] == name
                ]
                if fault in self.cached_causes and traffic:
                    reasons.add(f"{phase}:cached_answer_queried_upstream")
                if fault == AUTHORITY and not any(
                    row["authority"] == addresses[self.secondary] and row["rcode"] == "NXDOMAIN"
                    for row in traffic
                ):
                    reasons.add(f"{phase}:{resolver}:missing_authority_exchange")
        if data["impact"]["service_violation"] != bool(faults):
            reasons.add(f"{phase}:unexpected_service_impact")
        return reasons

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Admit only observed negative answers with the expected source and recovery."""
        faults = self.faults[self.kind]
        reasons = self._check_phase("baseline", ()) | self._check_phase(phase, faults)
        if recovery is not None:
            reasons |= self._check_phase("recovery", ())
            if faults == (CACHE, AUTHORITY):
                reasons |= self._check_phase("cache_remains", (CACHE,))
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
        """Remove all DNS helpers before releasing the topology."""
        errors = []
        try:
            for node in reversed(tuple(self.resolver_lab.containers)):
                try:
                    self.evidence["resolver_logs"][node] = self.resolver_lab.remove(node)
                except CommandError as exc:
                    errors.append(str(exc))
        finally:
            if self.owned:
                self._destroy_lab(case)
        if errors:
            raise CommandError("; ".join(errors))

"""Distinguish a cached reply for one name from reuse of a signed name interval."""

import time
from dataclasses import replace

from graynet.environments.dns_resolver import upstream_exchanges
from graynet.environments.fabric_capture import capture_packets
from graynet.environments.fabric_dns_cache import CACHE, DnsCacheBackend
from graynet.environments.fabric_multisite import SITES
from graynet.environments.signed_dns import (
    ANSWER_TTL,
    IMAGE,
    PROOF_TTL,
    RANGES,
    ZONE,
    ZONE_ROOT,
    SignedAuthority,
    covering_intervals,
)
from graynet.evaluation.validation import ValidationReport
from graynet.runtime.commands import CommandError
from graynet.scenarios.definitions import CaseDefinition

WORKLOAD = "dnssec_cache_fabric"
PROOF = "proof"
FAULTS = {
    "none": (),
    "retained_negative_answer": (CACHE,),
    "retained_signed_interval": (PROOF,),
    "paired_cached_denials": (CACHE, PROOF),
}


class DnssecCacheBackend(DnsCacheBackend):
    """Require real signed denials and a healthy comparison outside the interval."""

    faults = FAULTS
    image = IMAGE
    dnssec = True
    cached_causes = frozenset({CACHE, PROOF})

    def __init__(self, case: CaseDefinition) -> None:
        super().__init__(case)
        interval = case.workload.get("interval")
        if interval not in RANGES:
            raise ValueError("choose a signed interval for the DNSSEC case")
        prime, covered, outside = RANGES[interval]
        self.probe = f"{prime}.{ZONE}"
        self.covered = f"{covered}.{ZONE}"
        self.outside = f"{outside}.{ZONE}"
        self.signed_answers = {self.covered: "10.83.14.2", self.outside: "10.83.24.2"}
        self.addresses.update(self.signed_answers)
        self.signed_node = f"{self.cached_resolver[:3]}-api"
        self.proof_resolver = (
            self.cached_resolver if self.layout == "shared" else self.resolvers[self.secondary[:3]]
        )
        self.resolver_lab.addresses[self.signed_node] = self.network.hosts[self.signed_node].address
        self.signed = SignedAuthority(self.resolver_lab, self.signed_node, self.signed_answers)
        self.serial = 1
        self.proof_seeded = False

    @property
    def authority_nodes(self) -> tuple[str, ...]:
        """Include the authority for the signed service names."""
        return (*super().authority_nodes, self.signed_node)

    @property
    def observed_names(self) -> tuple[str, ...]:
        """Include the name observed during the transition."""
        return (*super().observed_names, self.probe)

    def _start_dns_servers(self) -> None:
        self.signed.start()
        self._await_signed_zone(present=True)
        for node in self.authorities:
            self.resolver_lab.start_server(node, self._authority_config())
        for node in self.resolvers.values():
            self.resolver_lab.start_server(node, self._resolver_config(node), validate=True)

    def _resolver_config(self, node: str) -> str:
        enabled = node == self.proof_resolver and PROOF in self.faults[self.kind]
        return (
            super()._resolver_config(node)
            + f"""
server:
    local-zone: "{ZONE}" transparent
    domain-insecure: "svc.graynet.test."
    domain-insecure: "stock.graynet.test."
    trust-anchor: "{self.signed.anchor}"
    aggressive-nsec: {"yes" if enabled else "no"}
stub-zone:
    name: "{ZONE}"
    stub-addr: {self.resolver_lab.addresses[self.signed_node]}
"""
        )

    def _await_signed_zone(self, *, present: bool) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            rows = self._lookups(
                [(self.clients[SITES[0]], self.signed_node, name) for name in self.signed_answers]
            )
            if all(
                (row["answers"] == [self.signed_answers[row["name"]]])
                if present
                else row["rcode"] == "NXDOMAIN"
                for row in rows
            ):
                return
            time.sleep(0.2)
        raise CommandError("the signed authority did not publish the intended records")

    def _publish_signed(self, serial: int) -> None:
        self.signed.publish(serial)
        self.serial = serial
        self._await_signed_zone(present=serial != 2)
        for name in self.signed_answers:
            self.events.append(
                {
                    "time": time.time(),
                    "authority": self.signed_node,
                    "name": name,
                    "serial": serial,
                    "change": "withdraw" if serial == 2 else "publish",
                }
            )

    def inject(self, case: CaseDefinition) -> None:
        """Prime the same unrelated signed denial in all variants."""
        super().inject(case)
        self._publish_signed(2)
        time.sleep(ANSWER_TTL + 1)
        with capture_packets(self.namespaces, self._capture_filter()) as captures:
            rows = self._lookups(
                [
                    (self.clients[site], resolver, self.probe)
                    for site, resolver in self.resolvers.items()
                ]
            )
        upstream = upstream_exchanges(captures)
        self.evidence["proof_refresh"] = {
            "clients": rows,
            "upstream": upstream,
            "captures": captures,
        }
        self.proof_seeded = PROOF in self.faults[self.kind]
        for row in rows:
            intervals = covering_intervals(row.get("nsec", []), self.covered)
            if (
                row["rcode"] != "NXDOMAIN"
                or not row["authenticated"]
                or not intervals
                or covering_intervals(row.get("nsec", []), self.outside)
            ):
                raise CommandError("the earlier signed answer did not distinguish the tested names")
        if any(row["name"] in self.signed_answers for row in upstream):
            raise CommandError("a measured name was queried before republication")
        self._publish_signed(3)

    def _direct_queries(self) -> list[tuple[str, str, str]]:
        return super()._direct_queries() + [
            (self.clients[SITES[0]], self.signed_node, name) for name in self.signed_answers
        ]

    def _affected(self, faults: tuple[str, ...]) -> dict[tuple[str, str], str]:
        affected = super()._affected(faults)
        if PROOF in faults:
            affected[self.proof_resolver, self.covered] = PROOF
        return affected

    def reserve_agent_window(self, timeout_seconds: int) -> None:
        """Admit time budgets that fit the lifetime of the retained proof."""
        if timeout_seconds + 120 >= PROOF_TTL:
            raise ValueError("investigation may outlast the signed denial")

    def recover(self, case: CaseDefinition) -> None:
        """Clear the exact reply before clearing the independently retained proof."""
        if self.serial == 2:
            self._publish_signed(3)
        super().recover(case)
        if self.proof_seeded:
            if CACHE in self.faults[self.kind] and "incident" in self.evidence["phases"]:
                self._measure("proof_remains")
            self.resolver_lab.control(self.proof_resolver, "reload")
            self.proof_seeded = False

    def _check_phase(self, phase: str, faults: tuple[str, ...]) -> set[str]:
        reasons = super()._check_phase(phase, faults)
        earlier = next(
            (
                row
                for row in self.evidence.get("proof_refresh", {}).get("clients", [])
                if row["server"] == self.proof_resolver
            ),
            None,
        )
        intervals = covering_intervals(earlier["nsec"], self.covered) if earlier else set()
        for window in self.evidence["phases"][phase]["windows"]:
            for row in window["requests"]:
                if row["name"] not in self.signed_answers:
                    continue
                if not row.get("authenticated"):
                    reasons.add(f"{phase}:unsigned_or_unvalidated_answer")
                if PROOF in faults and (row["server"], row["name"]) == (
                    self.proof_resolver,
                    self.covered,
                ):
                    if not intervals & covering_intervals(row.get("nsec", []), self.covered):
                        reasons.add(f"{phase}:missing_earlier_interval")
        return reasons

    def validate(self, baseline, incident, recovery=None, *, phase="incident") -> ValidationReport:
        """Verify both DNS symptoms and the intermediate recovery."""
        result = super().validate(baseline, incident, recovery, phase=phase)
        if recovery is not None and self.faults[self.kind] == (CACHE, PROOF):
            reasons = {*result.reasons, *self._check_phase("proof_remains", (PROOF,))}
            return replace(result, valid=not reasons, reasons=tuple(sorted(reasons)))
        return result

    def teardown(self, case: CaseDefinition) -> None:
        """Keep the authority log before removing all owned helpers."""
        try:
            if self.signed_node in self.resolver_lab.containers:
                self.evidence["signed_authority_log"] = self.resolver_lab.execute(
                    self.signed_node,
                    "sh",
                    "-c",
                    f"test ! -f {ZONE_ROOT}/named.log || tail -60 {ZONE_ROOT}/named.log",
                )
        finally:
            super().teardown(case)

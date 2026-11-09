"""An investigation that uses only the public fabric broker."""

import json
from dataclasses import replace

from graynet.agents.base import FabricDiagnosis
from graynet.agents.control_walkthrough import diagnose_control
from graynet.agents.dns_cache_walkthrough import diagnose_dns_cache
from graynet.agents.dns_walkthrough import diagnose_dns
from graynet.agents.health_queue_walkthrough import diagnose_health_queue
from graynet.agents.health_walkthrough import diagnose_health_feedback
from graynet.agents.http_body_walkthrough import diagnose_http_body
from graynet.agents.multisite_walkthrough import diagnose_multisite
from graynet.agents.operations_walkthrough import diagnose_operations
from graynet.agents.programming_walkthrough import diagnose_programming
from graynet.agents.replication_walkthrough import diagnose_replication
from graynet.agents.tcp_close_walkthrough import diagnose_tcp_close
from graynet.agents.tcp_nat_walkthrough import diagnose_tcp_nat
from graynet.evaluation.fabric_diagnosis import service_impact, traffic_findings
from graynet.tools.broker import ToolBroker
from graynet.tools.fabric import MAX_TRACES
from graynet.tools.network import NetworkTools

MAX_CALLS = 32
TIMEOUT_SECONDS = 60


class FabricWalkthrough:
    """Compare service measurements, then trace examples and inspect their devices."""

    def __init__(self, tools: NetworkTools) -> None:
        self.tools = tools
        self.trace: list[dict] = []

    def diagnose(self, incident: str) -> FabricDiagnosis:
        """Run a bounded investigation and cite the supporting observations."""
        broker = ToolBroker(self.tools, max_calls=MAX_CALLS, timeout_seconds=TIMEOUT_SECONDS)
        self.trace = broker.trace

        def call(tool: str, **arguments) -> dict:
            reply = broker.dispatch(
                {
                    "jsonrpc": "2.0",
                    "id": len(self.trace) + 1,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                }
            )
            if reply is None or "error" in reply or reply["result"].get("isError"):
                raise RuntimeError(f"diagnostic tool failed: {tool}")
            return json.loads(reply["result"]["content"][0]["text"])

        inventory = call("network_inventory")
        call("request_metrics", phase="baseline", group_by="all")
        active = call("request_metrics", phase="incident", group_by="all")
        state = service_impact(self.trace)
        tools = {tool["name"] for tool in self.tools.definitions()}
        if state is not None and "database_status" in tools:
            answer = diagnose_replication(call, inventory, state)
            return replace(answer, evidence=self._references())
        if state is not True:
            explanation = (
                "Requests stayed within the service requirement in each measured window."
                if state is False
                else "The measured windows do not establish a repeatable service violation."
            )
            return FabricDiagnosis(state, None, None, None, explanation, self._references())

        if "control_history" in tools:
            return replace(diagnose_control(call, inventory), evidence=self._references())
        if "response_samples" in tools:
            return replace(diagnose_operations(call, inventory), evidence=self._references())
        if "checker_activity" in tools:
            return replace(diagnose_health_queue(call, inventory), evidence=self._references())
        if "load_balancer" in tools:
            return replace(diagnose_health_feedback(call, inventory), evidence=self._references())
        if "forwarding_history" in tools:
            return replace(diagnose_programming(call, inventory), evidence=self._references())
        if "translation_counters" in tools:
            return replace(diagnose_tcp_nat(call, inventory), evidence=self._references())
        if "socket_calls" in tools:
            return replace(diagnose_http_body(call, inventory), evidence=self._references())
        if "packet_headers" in tools:
            return replace(diagnose_tcp_close(call, inventory), evidence=self._references())
        if "resolver_upstream" in tools:
            return replace(diagnose_dns_cache(call, inventory), evidence=self._references())
        if "trace_dns" in tools:
            answer = diagnose_dns(call, inventory)
            return replace(answer, evidence=self._references())
        if "connection_history" in tools:
            return self._pool_diagnosis(call, inventory)
        if "service_workers" in tools:
            scope, location, cause, explanation = diagnose_multisite(
                call, inventory, active["allowed_miss_fraction"]
            )
            return FabricDiagnosis(True, scope, location, cause, explanation, self._references())

        for group in ("service", "client_rack", "replica"):
            call("request_metrics", phase="incident", group_by=group)
        requests = []
        for window in active["groups"]["all"]:
            ids = window["miss_examples"] + window["healthy_examples"]
            requests.extend(call("trace_requests", request_ids=ids[:MAX_TRACES])["requests"])

        client_racks = {row["client_rack"] for row in requests}
        replica_racks = {row["replica_rack"] for row in requests}
        for node in sorted(client_racks):
            call("device_observations", node=node, view="show_routes")
        for node in sorted(set(inventory["spines"]) | replica_racks):
            call("device_observations", node=node, view="show_bgp")
            call("device_observations", node=node, view="show_interfaces")
            call("device_observations", node=node, view="queue_activity")

        findings = traffic_findings(self.trace)
        if len(findings) != 1:
            return FabricDiagnosis(
                True,
                None,
                None,
                None,
                "The service missed its requirement. The observations do not establish one cause.",
                self._references(),
            )
        finding = findings[0]
        return FabricDiagnosis(
            True,
            finding.traffic,
            finding.component,
            finding.mechanism,
            finding.explanation,
            self._references(),
        )

    def _pool_diagnosis(self, call, inventory: dict) -> FabricDiagnosis:
        metrics = call("request_metrics", phase="incident", group_by="site")
        affected = [
            site
            for site, windows in metrics["groups"].items()
            if any(
                window["misses"] / window["requests"] >= metrics["allowed_miss_fraction"]
                for window in windows
            )
        ]
        if len(affected) != 1:
            return FabricDiagnosis(
                True,
                None,
                None,
                None,
                "The measurements show a service violation.",
                self._references(),
            )
        site = affected[0]
        baseline = call("path_history", site=site, phase="baseline")
        warmup = call("path_history", site=site, phase="warmup")
        active = call("path_history", site=site, phase="incident")
        warm_connections = call("connection_history", site=site, phase="warmup")
        active_connections = call("connection_history", site=site, phase="incident")
        links = active["response_path_counts"][0]
        link = max(links, key=links.get)
        endpoint = inventory["sites"][site]
        scope = (f"{endpoint['client']} to {endpoint['service']}",)
        first = active_connections["windows"][0][0]["completions"]
        last_warm = warm_connections["completions"][-len(first) :]
        reused = {row["port"] for row in first} == {row["port"] for row in last_warm}
        restored = (
            warmup["links"][link]["capacity_mbps"]
            < active["links"][link]["capacity_mbps"]
            == baseline["links"][link]["capacity_mbps"]
        )
        stable = active["forwarding"] == baseline["forwarding"]
        if not (reused and restored and stable):
            return FabricDiagnosis(
                True,
                scope,
                link,
                None,
                "The affected site missed its deadline and responses concentrated on one path.",
                self._references(),
            )
        explanation = (
            f"Only {scope[0]} missed the service deadline. Other sites stayed healthy. "
            f"The warmup slowdown on {link} caused its connections to finish last. The next "
            "wave reused those same ports and later waves kept sending on the same connections. "
            "The link capacity returned to baseline and the forwarding entries stayed stable. "
            "Reusing the most recently completed connections concentrated response traffic on "
            "one path after the initial capacity reduction ended. The resulting queue and "
            "dispatch delays kept queries past their deadline while the other path had spare capacity."
        )
        return FabricDiagnosis(
            True,
            scope,
            link,
            "connection reuse sustains congestion",
            explanation,
            self._references(),
        )

    def _references(self) -> tuple[str, ...]:
        return tuple(
            entry["observation_id"]
            for entry in self.trace
            if entry["status"] == "completed"
            and entry["tool"] != "network_inventory"
            and entry["result"].get("exit_code", 0) == 0
        )

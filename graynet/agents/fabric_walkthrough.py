"""An investigation that uses only the public fabric broker."""

import json

from graynet.agents.base import FabricDiagnosis
from graynet.agents.multisite_walkthrough import diagnose_multisite
from graynet.evaluation.fabric_diagnosis import service_impact, traffic_findings
from graynet.tools.broker import ToolBroker
from graynet.tools.fabric import MAX_TRACES, FabricTools

MAX_CALLS = 32
TIMEOUT_SECONDS = 60


class FabricWalkthrough:
    """Compare service measurements, then trace examples and inspect their devices."""

    def __init__(self, tools: FabricTools) -> None:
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
        if state is not True:
            explanation = (
                "Requests stayed within the service requirement in each measured window."
                if state is False
                else "The measured windows do not establish a repeatable service violation."
            )
            return FabricDiagnosis(state, None, None, None, explanation, self._references())

        if any(tool["name"] == "service_workers" for tool in self.tools.definitions()):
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

    def _references(self) -> tuple[str, ...]:
        return tuple(
            entry["observation_id"]
            for entry in self.trace
            if entry["status"] == "completed"
            and entry["tool"] != "network_inventory"
            and entry["result"].get("exit_code", 0) == 0
        )

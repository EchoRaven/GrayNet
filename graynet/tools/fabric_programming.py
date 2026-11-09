"""Read request paths and recorded BGP and forwarding tables."""

from graynet.environments.fabric_programming import ProgrammingBackend
from graynet.tools.fabric import FabricTools


class ProgrammingTools(FabricTools):
    """Offer the same read-only measurements for each endpoint update."""

    def __init__(self, backend: ProgrammingBackend) -> None:
        super().__init__(backend)
        self.groups = (*self.groups, "address_pair")
        self.prefixes = (backend.new_client.prefix, backend.new_service.prefix)
        self.pairs = self._pairs()

    def _pairs(self) -> tuple[str, ...]:
        backend = self.backend
        return tuple(
            f"{source} to {target}"
            for source in (
                backend.new_client.legacy,
                backend.new_client.address,
                backend.hosts[backend.observer].address,
            )
            for target in (backend.new_service.legacy, backend.new_service.address)
        )

    def definitions(self) -> list[dict]:
        """Describe route history and bounded request records."""
        tools = [
            tool
            for tool in super().definitions()
            if tool["name"] not in ("service_workers", "http_probe", "device_observations")
        ]
        for name, description, properties in (
            (
                "forwarding_history",
                "Compare received BGP paths and installed kernel routes for an endpoint prefix.",
                {
                    "node": {"enum": list(self.backend.monitors)},
                    "prefix": {"enum": list(self.prefixes)},
                },
            ),
            (
                "endpoint_history",
                "Read the recorded endpoint route announcements and withdrawals.",
                {},
            ),
            (
                "connection_samples",
                "List observed TCP attempts for one address pair and measurement window.",
                {
                    "address_pair": {"enum": list(self.pairs)},
                    "phase": {"enum": list(self.phases)},
                    "window": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": self.backend.case.validation.min_samples,
                    },
                },
            ),
        ):
            tools.append(
                {
                    "name": name,
                    "description": description,
                    "annotations": {"readOnlyHint": True},
                    "inputSchema": {
                        "type": "object",
                        "properties": properties,
                        "required": list(properties),
                        "additionalProperties": False,
                    },
                }
            )
        return tools

    def call(self, name: str, arguments: dict) -> dict:
        """Return operational data without access to experiment settings."""
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        if name == "network_inventory" and not arguments:
            return {
                **super().call(name, arguments),
                "recorded_prefixes": list(self.prefixes),
                "recorded_spines": list(self.backend.monitors),
                "measured_address_pairs": list(self.pairs),
            }
        if name == "forwarding_history" and set(arguments) == {"node", "prefix"}:
            node, prefix = arguments["node"], arguments["prefix"]
            if node not in self.backend.monitors or prefix not in self.prefixes:
                raise ValueError("choose a recorded spine and endpoint prefix")
            records = {}
            for phase in self.phases:
                state = self.backend.evidence["phases"][phase]["routing"][node]
                records[phase] = {
                    **state["routes"][prefix],
                    "peer_states": state["peer_states"],
                    "forwarding_process_state": (
                        "stopped" if state["forwarding_process"] == "T" else "running"
                    ),
                }
            return {"node": node, "prefix": prefix, "phases": records}
        if name == "endpoint_history" and not arguments:
            return {"events": self.backend.evidence["route_events"]}
        if name == "connection_samples" and set(arguments) == {"address_pair", "phase", "window"}:
            pair, phase, index = arguments["address_pair"], arguments["phase"], arguments["window"]
            if (
                pair not in self.pairs
                or phase not in self.phases
                or type(index) is not int
                or not 1 <= index <= self.backend.case.validation.min_samples
            ):
                raise ValueError("choose a measured address pair and window")
            window = self.backend.evidence["phases"][phase]["windows"][index - 1]
            fields = ("id", "source_port", "status", "latency_ms")
            return {
                **arguments,
                "attempts": [
                    {key: row[key] for key in fields}
                    for row in window["requests"]
                    if row["address_pair"] == pair
                ],
            }
        if name not in ("request_metrics", "trace_requests"):
            raise ValueError("unknown forwarding tool or invalid arguments")
        return super().call(name, arguments)

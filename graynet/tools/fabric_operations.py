"""Read both services and the checking subsystem through one fixed tool set."""

from collections import defaultdict
from statistics import median

from graynet.environments.fabric_operations import OperationsBackend, combined_requests
from graynet.environments.http_body_workload import DEADLINE_MS, PORT, SMALL
from graynet.tools.fabric_health import MAX_HTTP_PROBES
from graynet.tools.fabric_health_queue import HealthQueueTools


class OperationsTools(HealthQueueTools):
    """Expose the same operational sources for causal and incidental failures."""

    def __init__(self, backend: OperationsBackend) -> None:
        super().__init__(backend)

    def definitions(self) -> list[dict]:
        """Describe catalog, response, checking, and routing observations."""
        tools = super().definitions()
        for tool in tools:
            if tool["name"] == "request_metrics":
                tool["description"] = (
                    "Compare both services against their response requirements over repeated workloads."
                )
                tool["inputSchema"]["properties"]["group_by"]["enum"] = [
                    "all",
                    "service",
                    "client",
                    "replica",
                    "service_replica",
                    "service_replica_request",
                ]
            elif tool["name"] == "request_samples":
                tool["description"] = (
                    "Read catalog request times and the serving replica for one client and repetition."
                )
        phase = {"enum": ["baseline", "incident"]}
        window = {
            "type": "integer",
            "minimum": 1,
            "maximum": self.backend.case.validation.min_samples,
            "description": "Measurement repetitions start at 1.",
        }
        client = {"enum": list(self.backend.measured_clients)}
        replica = {"enum": list(self.backend.responses.replicas)}
        common = {"phase": phase, "window": window, "client": client, "replica": replica}
        specs = (
            (
                "response_samples",
                "Read response status, declared length, received bytes, and socket tuple.",
                common,
            ),
            (
                "socket_calls",
                "Read recorded server writes and shutdowns for one measured response connection.",
                {**common, "client_port": {"type": "integer", "minimum": 1, "maximum": 65535}},
            ),
            (
                "response_packets",
                "Read captured connection termination packets for one measured response connection.",
                {
                    **common,
                    "device": {"enum": list(self.backend.responses.collectors)},
                    "client_port": {"type": "integer", "minimum": 1, "maximum": 65535},
                },
            ),
            (
                "response_probe",
                "Send one fresh response request and record client bytes, server socket calls, and termination packets.",
                {
                    "client": client,
                    "replica": replica,
                    "method": {"enum": ["GET", "POST"]},
                    "bytes": {
                        "type": "integer",
                        "minimum": SMALL,
                        "maximum": self.backend.responses.large_bytes,
                        "enum": [SMALL, self.backend.responses.large_bytes],
                    },
                },
            ),
        )
        return tools + [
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
            for name, description, properties in specs
        ]

    def call(self, name: str, arguments: dict) -> dict:
        """Read measured evidence or send a bounded diagnostic probe."""
        if name not in ("response_samples", "socket_calls", "response_packets", "response_probe"):
            result = super().call(name, arguments)
            if name == "network_inventory":
                result.update(
                    {
                        "response_replicas": {
                            node: self.backend.hosts[node].address
                            for node in self.backend.responses.replicas
                        },
                        "response_port": PORT,
                        "response_sizes": [SMALL, self.backend.responses.large_bytes],
                        "response_observation_points": list(self.backend.responses.collectors),
                        "service_deadlines_ms": {"catalog": 180, "responses": DEADLINE_MS},
                    }
                )
            return result
        self._validate_arguments(name, arguments)
        if name == "response_probe":
            if self.probes >= MAX_HTTP_PROBES:
                raise ValueError("fresh HTTP probe limit reached")
            self.probes += 1
            return self.backend.responses.probe(
                arguments["client"], arguments["replica"], arguments["method"], arguments["bytes"]
            )
        window = self.backend.evidence["phases"][arguments["phase"]]["windows"][
            arguments["window"] - 1
        ]["responses"]
        rows = [
            row
            for row in window["requests"]
            if row["client"] == arguments["client"] and row["replica"] == arguments["replica"]
        ]
        if name == "response_samples":
            return {**arguments, "requests": rows}
        port = arguments["client_port"]
        if not any(row["source_port"] == port for row in rows):
            raise ValueError("choose a source port from this measured response repetition")
        peer = self.backend.hosts[arguments["client"]].address
        if name == "socket_calls":
            return {
                **arguments,
                "calls": [
                    row
                    for row in window["socket_calls"][arguments["replica"]]
                    if row["peer"] == peer and row["peer_port"] == port
                ],
            }
        address = self.backend.hosts[arguments["replica"]].address
        packets = [
            row
            for row in window["packets"]
            if row["device"] == arguments["device"]
            and (
                (row["source"] == address and row["destination_port"] == port)
                or (row["destination"] == address and row["source_port"] == port)
            )
        ]
        return {
            **arguments,
            "headers": packets[:80],
            "total_headers": len(packets),
            "truncated": len(packets) > 80,
        }

    def _metrics(self, phase: str, group: str) -> dict:
        groups = defaultdict(list)
        for window in self.backend.evidence["phases"][phase]["windows"]:
            buckets = defaultdict(list)
            for row in combined_requests(window):
                if group == "all":
                    key = "all"
                elif group in ("service", "client", "replica"):
                    key = row[group]
                else:
                    key = f"{row['service']}/{row['replica']}"
                    if group == "service_replica_request":
                        key += (
                            f"/{row['method']}/{row['bytes']}"
                            if row["service"] == "responses"
                            else "/GET/work"
                        )
                buckets[key].append(row)
            for key, rows in buckets.items():
                groups[key].append(
                    {
                        "requests": len(rows),
                        "misses": sum(row["missed"] for row in rows),
                        "median_ms": median(row["latency_ms"] for row in rows),
                    }
                )
        return {
            "phase": phase,
            "group_by": group,
            "allowed_miss_fraction": self.backend.case.validation.threshold,
            "service_deadlines_ms": {"catalog": 180, "responses": DEADLINE_MS},
            "groups": dict(groups),
        }

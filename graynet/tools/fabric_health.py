"""Expose service, load-balancer, checker, and routing observations."""

import json

from graynet.environments.fabric import percentile95
from graynet.environments.fabric_health import (
    SERVICE_PORT,
    HealthFeedbackBackend,
    request_missed,
)
from graynet.tools.network import NetworkTools

PHASES = ("baseline", "incident")
MAX_PACKET_HEADERS = 120
MAX_HTTP_PROBES = 8
STATS_FIELDS = (
    "svname",
    "status",
    "weight",
    "qcur",
    "qmax",
    "scur",
    "stot",
    "qtime",
    "qtime_max",
    "rtime",
    "rtime_max",
)


class HealthFeedbackTools(NetworkTools):
    """Provide bounded operational data without supervisor control access."""

    def __init__(self, backend: HealthFeedbackBackend) -> None:
        self.backend = backend
        self.probes = 0
        self.destinations = (
            backend.new_service.address,
            *(backend.hosts[node].address for node in backend.capacities),
        )
        super().__init__(
            backend.case.environment,
            lab_name=backend.LAB_NAME,
            workload_lock=backend.workload_lock,
            policy=backend.network.policy,
        )

    def definitions(self) -> list[dict]:
        """Describe the same observations for healthy and faulty cases."""
        phase = {"enum": list(PHASES)}
        window = {
            "type": "integer",
            "description": "Measurement windows are numbered from 1.",
            "minimum": 1,
            "maximum": self.backend.case.validation.min_samples,
        }
        specs = (
            (
                "network_inventory",
                "List network devices, service addresses, and operational configuration.",
                {},
            ),
            (
                "request_metrics",
                "Compare measured HTTP outcomes with the service requirement.",
                {"phase": phase, "group_by": {"enum": ["all", "client", "replica"]}},
            ),
            (
                "request_samples",
                "Read request times and the replica that returned each response.",
                {
                    "phase": phase,
                    "window": window,
                    "client": {"enum": list(self.backend.measured_clients)},
                },
            ),
            (
                "load_balancer",
                "Read timestamped membership, request counts, and queue statistics.",
                {"phase": phase, "window": window},
            ),
            (
                "health_checks",
                "Read the supervisor's HTTP check results and membership changes.",
                {"phase": phase, "replica": {"enum": list(self.backend.capacities)}},
            ),
            (
                "service_probes",
                "Read direct service and health requests from every client site.",
                {"phase": phase},
            ),
            (
                "forwarding_history",
                "Read received BGP routes, installed kernel routes, and peer states.",
                {
                    "node": {"enum": list(self.backend.monitors)},
                    "prefix": {"enum": [self.backend.new_service.prefix]},
                },
            ),
            (
                "packet_headers",
                "Read captured TCP handshakes involving one address at a router.",
                {
                    "phase": phase,
                    "device": {"enum": list(self.backend.collectors)},
                    "address": {"enum": list(self.destinations)},
                },
            ),
            (
                "http_probe",
                "Send a fresh HTTP request from a client to a service or health address.",
                {
                    "client": {"enum": list(self.backend.measured_clients)},
                    "destination": {"enum": list(self.destinations)},
                    "path": {"enum": ["/health", "/work"]},
                },
            ),
        )
        return [
            {
                "name": name,
                "description": description,
                "annotations": {"readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": fields,
                    "required": list(fields),
                    "additionalProperties": False,
                },
            }
            for name, description, fields in specs
        ]

    def _validate_arguments(self, name: str, arguments: dict) -> None:
        definitions = {
            tool["name"]: tool["inputSchema"]["properties"] for tool in self.definitions()
        }
        fields = definitions.get(name)
        if fields is None or not isinstance(arguments, dict) or set(arguments) != set(fields):
            raise ValueError("unknown service observation or invalid arguments")
        for key, field in fields.items():
            value = arguments[key]
            if "enum" in field and value not in field["enum"]:
                raise ValueError(f"invalid {key}")
            if field.get("type") == "integer" and (
                type(value) is not int or not field["minimum"] <= value <= field["maximum"]
            ):
                raise ValueError(f"invalid {key}")

    def call(self, name: str, arguments: dict) -> dict:
        """Validate a query before reading records or sending a bounded probe."""
        self._validate_arguments(name, arguments)
        backend = self.backend
        if name == "network_inventory":
            return {
                "clients": list(backend.measured_clients),
                "routers": sorted(backend.network.policy.routers),
                "links": backend.links,
                "load_balancer": backend.proxy,
                "replicas": {
                    node: {
                        "address": backend.hosts[node].address,
                        "max_connections": capacity,
                        "weight": capacity,
                    }
                    for node, capacity in backend.capacities.items()
                },
                "health_supervisor": backend.monitor,
                "health_targets": {
                    node: backend.new_service.address
                    if node == backend.service
                    else backend.hosts[node].address
                    for node in backend.capacities
                },
                "service_port": SERVICE_PORT,
                "recorded_prefixes": [backend.new_service.prefix],
                "routing_observers": list(backend.monitors),
                "packet_observers": list(backend.collectors),
            }
        if name == "http_probe":
            if self.probes >= MAX_HTTP_PROBES:
                raise ValueError("fresh HTTP probe limit reached")
            self.probes += 1
            result = json.loads(
                backend._call(
                    arguments["client"],
                    "request",
                    arguments["destination"],
                    arguments.get("port", SERVICE_PORT),
                    arguments["path"],
                    1.0,
                )
            )
            return {**arguments, **result}
        if name == "forwarding_history":
            return {
                **arguments,
                "phases": {
                    phase: {
                        **backend.evidence["phases"][phase]["routing"][arguments["node"]]["routes"][
                            arguments["prefix"]
                        ],
                        "peer_states": backend.evidence["phases"][phase]["routing"][
                            arguments["node"]
                        ]["peer_states"],
                    }
                    for phase in PHASES
                },
            }
        data = backend.evidence["phases"][arguments["phase"]]
        if name == "request_metrics":
            return self._metrics(arguments["phase"], arguments["group_by"])
        if name == "health_checks":
            return {
                **arguments,
                "checks": [row for row in data["checks"] if row["node"] == arguments["replica"]],
            }
        if name == "service_probes":
            return {**arguments, "requests": data["direct"]}
        if name == "packet_headers":
            headers = [
                line
                for line in data["captures"][arguments["device"]]
                if arguments["address"] + "." in line
            ]
            return {
                **arguments,
                "headers": headers[:MAX_PACKET_HEADERS],
                "total_headers": len(headers),
                "truncated": len(headers) > MAX_PACKET_HEADERS,
            }
        window = data["windows"][arguments["window"] - 1]
        if name == "request_samples":
            return {
                **arguments,
                "requests": [
                    row for row in window["requests"] if row["client"] == arguments["client"]
                ],
            }
        return {
            **arguments,
            "samples": [
                {
                    "time": sample["time"],
                    "rows": [{key: row[key] for key in STATS_FIELDS} for row in sample["rows"]],
                }
                for sample in window["queues"]
            ],
        }

    def _metrics(self, phase: str, group: str) -> dict:
        backend = self.backend
        keys = (
            {"all"}
            if group == "all"
            else set(backend.measured_clients if group == "client" else backend.capacities)
        )
        groups = {}
        for key in sorted(keys):
            records = []
            for window in backend.evidence["phases"][phase]["windows"]:
                rows = [row for row in window["requests"] if group == "all" or row[group] == key]
                records.append(
                    {
                        "requests": len(rows),
                        "misses": sum(request_missed(row, backend.deadline_ms) for row in rows),
                        "p95_ms": percentile95([row["latency_ms"] for row in rows])
                        if rows
                        else None,
                    }
                )
            groups[key] = records
        return {
            "phase": phase,
            "group_by": group,
            "deadline_ms": backend.deadline_ms,
            "allowed_miss_fraction": backend.case.validation.threshold,
            "groups": groups,
        }

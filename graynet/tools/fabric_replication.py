"""Read application, database and transport observations from the lab."""

from statistics import median

from graynet.environments.fabric_replication import OPERATIONS, READ, ReplicaFabricBackend
from graynet.tools.network import NetworkTools

PHASES = ("baseline", "incident")
GROUPS = ("all", "client_operation")


class ReplicaFabricTools(NetworkTools):
    """Expose the same observations for every database failover variant."""

    def __init__(self, backend: ReplicaFabricBackend) -> None:
        self.backend = backend
        self.frontends = tuple(backend.clients.values())
        self.databases = tuple(backend.databases.values())
        super().__init__(
            backend.case.environment,
            lab_name=backend.LAB_NAME,
            workload_lock=backend.workload_lock,
            policy=backend.network.policy,
        )

    def definitions(self) -> list[dict]:
        """Describe read-only telemetry and its input bounds."""
        specs = (
            ("network_inventory", "List frontends, databases, routers and links.", {}),
            (
                "request_metrics",
                "Compare measured read freshness and commit latency.",
                {"phase": PHASES, "group_by": GROUPS},
            ),
            (
                "query_samples",
                "Read measured results for a frontend and operation.",
                {"phase": PHASES, "client": self.frontends, "operation": OPERATIONS},
            ),
            (
                "database_status",
                "Compare role, timeline and replication records for a database.",
                {"database": self.databases},
            ),
            ("application_history", "Read catalog publication, writer and read-pool records.", {}),
            (
                "transport_history",
                "Compare interface carrier and database connections over time.",
                {"client": self.frontends},
            ),
        )
        return [
            {
                "name": name,
                "description": description,
                "annotations": {"readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {key: {"enum": list(values)} for key, values in fields.items()},
                    "required": list(fields),
                    "additionalProperties": False,
                },
            }
            for name, description, fields in specs
        ]

    def call(self, name: str, arguments: dict) -> dict:
        """Return one bounded set of operational records."""
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in self.definitions()}
        fields = schemas.get(name)
        if (
            fields is None
            or not isinstance(arguments, dict)
            or set(arguments) != set(fields)
            or any(arguments[key] not in schema["enum"] for key, schema in fields.items())
        ):
            raise ValueError("unknown database tool or invalid arguments")
        if name == "network_inventory":
            return {
                "frontends": list(self.frontends),
                "databases": self.backend.cluster.addresses.copy(),
                "routers": sorted(self.policy.routers),
                "links": [
                    link["endpoints"] for link in self.backend.network.topology["topology"]["links"]
                ],
            }
        evidence = self.backend.evidence
        phases = evidence["phases"]
        if name == "request_metrics":
            return self._metrics(arguments["phase"], arguments["group_by"])
        if name == "query_samples":
            return {
                **arguments,
                "windows": [
                    [
                        row
                        for row in window["requests"]
                        if row["client"] == arguments["client"]
                        and row["operation"] == arguments["operation"]
                    ]
                    for window in phases[arguments["phase"]]["windows"]
                ],
            }
        if name == "database_status":
            node = arguments["database"]
            return {
                "database": node,
                "phases": {phase: phases[phase]["databases"][node] for phase in PHASES},
            }
        if name == "application_history":
            return {
                "events": [
                    row for row in evidence["operations"] if row["event"] != "link_state_change"
                ]
            }
        client = arguments["client"]
        return {
            "client": client,
            "phases": {
                phase: {**row, "database_reachable": row["database_reachable"][client]}
                for phase, row in evidence["transport"].items()
                if phase in (*PHASES, "partition")
            },
        }

    def _metrics(self, phase: str, group_by: str) -> dict:
        data = self.backend.evidence["phases"][phase]
        groups: dict[str, list[dict]] = {}
        for window in data["windows"]:
            buckets: dict[str, list[dict]] = {}
            for row in window["requests"]:
                group = "all" if group_by == "all" else f"{row['client']}/{row['operation']}"
                buckets.setdefault(group, []).append(row)
            for group, rows in buckets.items():
                groups.setdefault(group, []).append(
                    {
                        "requests": len(rows),
                        "misses": sum(row["missed"] for row in rows),
                        "median_ms": round(median(row["latency_ms"] for row in rows), 2),
                        "versions_read": sorted(
                            {row["version"] for row in rows if row["operation"] == READ}
                        ),
                        "databases": sorted({row["database"] for row in rows}),
                    }
                )
        return {
            "phase": phase,
            "group_by": group_by,
            "allowed_miss_fraction": self.backend.case.validation.threshold,
            "windows_to_violate": len(data["windows"]),
            "last_acknowledged_version": data["impact"]["last_acknowledged_version"],
            "commit_limits_ms": data["impact"]["commit_limits_ms"],
            "groups": groups,
        }

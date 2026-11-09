"""Read client, resolver and authority observations for internal DNS."""

from collections import Counter
from statistics import median

from graynet.environments.fabric_dns_cache import DEADLINE_MS, DnsCacheBackend
from graynet.tools.network import NetworkTools

PHASES = ("baseline", "incident")
HISTORY_PHASES = (*PHASES, "transition")
GROUPS = ("all", "name", "resolver", "resolver_name")


class DnsCacheTools(NetworkTools):
    """Expose identical read-only observations in every cache case."""

    def __init__(self, backend: DnsCacheBackend) -> None:
        self.backend = backend
        self.resolvers = tuple(backend.resolvers.values())
        self.names = backend.observed_names
        self.upstream_names = ("all", *self.names) if backend.dnssec else self.names
        super().__init__(
            backend.case.environment,
            lab_name=backend.LAB_NAME,
            workload_lock=backend.workload_lock,
            policy=backend.network.policy,
        )

    def definitions(self) -> list[dict]:
        """Describe observed results and the filters that limit each response."""
        specs = (
            ("network_inventory", "List DNS authorities, resolvers and service names.", {}),
            (
                "request_metrics",
                "Compare response codes and latency in measured DNS windows.",
                {"phase": PHASES, "group_by": GROUPS},
            ),
            (
                "resolver_answers",
                "Read client responses for a name and resolver.",
                {"phase": HISTORY_PHASES, "resolver": self.resolvers, "name": self.names},
            ),
            (
                "authority_answers",
                "Read direct observations for one name at one authority.",
                {"phase": PHASES, "authority": self.backend.authority_nodes, "name": self.names},
            ),
            (
                "resolver_upstream",
                "Read captured upstream exchanges for one resolver and name.",
                {"phase": HISTORY_PHASES, "resolver": self.resolvers, "name": self.upstream_names},
            ),
            ("zone_history", "Read records of observed publications and withdrawals.", {}),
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
        """Return records from one operational view."""
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in self.definitions()}
        fields = schemas.get(name)
        if (
            fields is None
            or not isinstance(arguments, dict)
            or set(arguments) != set(fields)
            or any(arguments[key] not in schema["enum"] for key, schema in fields.items())
        ):
            raise ValueError("unknown DNS tool or invalid arguments")
        evidence = self.backend.evidence
        addresses = self.backend.resolver_lab.addresses
        if name == "network_inventory":
            return {
                "clients": list(self.backend.clients.values()),
                "authorities": {node: addresses[node] for node in self.backend.authority_nodes},
                "resolvers": {node: addresses[node] for node in self.resolvers},
                "names": list(self.backend.addresses),
                "routers": sorted(self.policy.routers),
            }
        if name == "zone_history":
            return {"events": evidence["zone_events"]}
        phase = arguments["phase"]
        if name == "request_metrics":
            return self._metrics(phase, arguments["group_by"])
        query = arguments["name"]
        if name == "authority_answers":
            authority = arguments["authority"]
            return {
                **arguments,
                "answers": [
                    row
                    for row in evidence["phases"][phase]["direct"]
                    if row["server"] == authority and row["name"] == query
                ],
            }
        resolver = arguments["resolver"]
        if phase == "transition":
            transition = evidence["refresh"]
            windows = [{"requests": [transition["client"]], "upstream": transition["upstream"]}]
            if proof := evidence.get("proof_refresh"):
                windows.append({"requests": proof["clients"], "upstream": proof["upstream"]})
        else:
            windows = evidence["phases"][phase]["windows"]
        if name == "resolver_answers":
            return {
                **arguments,
                "windows": [
                    [
                        row
                        for row in window["requests"]
                        if row["server"] == resolver and row["name"] == query
                    ]
                    for window in windows
                ],
            }
        by_address = {address: node for node, address in addresses.items()}
        return {
            **arguments,
            "windows": [
                [
                    {**row, "authority_node": by_address[row["authority"]]}
                    for row in window["upstream"]
                    if row["resolver"] == addresses[resolver]
                    and (query == "all" or row["name"] == query)
                ]
                for window in windows
            ],
        }

    def _metrics(self, phase: str, group: str) -> dict:
        windows = self.backend.evidence["phases"][phase]["windows"]
        groups: dict[str, list[dict]] = {}
        for window in windows:
            buckets: dict[str, list[dict]] = {}
            for row in window["requests"]:
                keys = {
                    "all": "all",
                    "name": row["name"],
                    "resolver": row["server"],
                    "resolver_name": f"{row['server']}/{row['name']}",
                }
                buckets.setdefault(keys[group], []).append(row)
            for key, rows in sorted(buckets.items()):
                durations = [row["latency_ms"] for row in rows if row["latency_ms"] is not None]
                groups.setdefault(key, []).append(
                    {
                        "requests": len(rows),
                        "misses": sum(row["missed"] for row in rows),
                        "response_codes": dict(Counter(row["rcode"] for row in rows)),
                        "median_ms": median(durations) if durations else None,
                    }
                )
        return {
            "phase": phase,
            "group_by": group,
            "deadline_ms": DEADLINE_MS,
            "allowed_miss_fraction": self.backend.case.validation.threshold,
            "windows_to_violate": len(windows),
            "groups": groups,
        }

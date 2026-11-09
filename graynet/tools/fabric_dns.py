"""Read DNS query and route observations from the anycast fabric."""

from graynet.environments.fabric_dns import (
    BLOCK,
    DEADLINE_MS,
    HOST_ROUTE,
    VIPS,
    DnsFabricBackend,
    _p95,
)
from graynet.tools.network import NetworkTools

PHASES = ("baseline", "earlier", "incident")


def _public_query(row: dict) -> dict:
    return {
        **row,
        "path": [
            {name: value for name, value in hit.items() if name != "timestamp"}
            for hit in row["path"]
        ],
    }


def _route_paths(record: dict) -> list[dict]:
    return [
        {
            "as_path": item.get("aspath", {}).get("string", item.get("path", "")),
            "selected": bool(item.get("bestpath")),
            "next_hops": [hop.get("ip") for hop in item.get("nexthops", [])],
            "peer": item.get("peer", {}).get("peerId"),
        }
        for item in record.get("paths", [])
    ]


class DnsFabricTools(NetworkTools):
    """Expose measurements and bounded live probes without route controls."""

    def __init__(self, backend: DnsFabricBackend) -> None:
        self.backend = backend
        super().__init__(
            backend.case.environment,
            lab_name=backend.LAB_NAME,
            workload_lock=backend.workload_lock,
            policy=backend.network.policy,
        )

    def definitions(self) -> list[dict]:
        """Describe the tool contract shared by all DNS variants."""
        phase = {"enum": list(PHASES)}
        specs = (
            ("network_inventory", "List DNS clients, addresses, and router adjacencies.", {}),
            (
                "request_metrics",
                "Compare DNS latency and timeouts by client and resolver.",
                {"phase": phase, "group_by": {"enum": ["all", "client_resolver"]}},
            ),
            (
                "dns_route",
                "Inspect BGP and installed forwarding for a resolver prefix at a router.",
                {
                    "phase": phase,
                    "node": {"enum": sorted(self.policy.routers)},
                    "prefix": {"enum": [BLOCK, HOST_ROUTE]},
                },
            ),
            (
                "trace_dns",
                "Read captured DNS packets for query IDs from the measurements.",
                {
                    "query_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 6,
                        "uniqueItems": True,
                        "items": {"type": "string"},
                    }
                },
            ),
            (
                "dns_probe",
                "Send fresh DNS queries from one client to one resolver.",
                {
                    "client": {"enum": list(self.backend.clients)},
                    "address": {"enum": list(VIPS)},
                    "count": {"type": "integer", "minimum": 1, "maximum": 3},
                },
            ),
        )
        return [
            {
                "name": name,
                "description": description,
                "annotations": {"readOnlyHint": name != "dns_probe"},
                "inputSchema": {
                    "type": "object",
                    "properties": props,
                    "required": list(props),
                    "additionalProperties": False,
                },
            }
            for name, description, props in specs
        ]

    def call(self, name: str, arguments: dict) -> dict:
        """Dispatch requests to known read only network operations."""
        backend = self.backend
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        if name == "network_inventory" and not arguments:
            return {
                "context": self.inventory,
                "resolver_addresses": list(VIPS),
                "clients": {
                    name: {
                        "address": backend.hosts[name].address,
                        "router": backend.hosts[name].rack,
                    }
                    for name in backend.clients
                },
                "router_asn": backend.asn,
                "links": [
                    row["endpoints"] for row in backend.network.topology["topology"]["links"]
                ],
            }
        if name == "request_metrics" and set(arguments) == {"phase", "group_by"}:
            phase, group = arguments["phase"], arguments["group_by"]
            if phase in PHASES and group in ("all", "client_resolver"):
                return self._metrics(phase, group)
        if name == "dns_route" and set(arguments) == {"phase", "node", "prefix"}:
            phase, node, prefix = arguments["phase"], arguments["node"], arguments["prefix"]
            if (
                phase in PHASES
                and isinstance(node, str)
                and node in self.policy.routers
                and prefix in (BLOCK, HOST_ROUTE)
            ):
                return self._routes(phase, node, prefix)
        if name == "trace_dns" and set(arguments) == {"query_ids"}:
            return self._trace(arguments["query_ids"])
        if name == "dns_probe" and set(arguments) == {"client", "address", "count"}:
            client, address, count = arguments["client"], arguments["address"], arguments["count"]
            if (
                client in backend.clients
                and address in VIPS
                and type(count) is int
                and 1 <= count <= 3
            ):
                return {
                    "queries": [_public_query(row) for row in backend.probe(client, address, count)]
                }
        raise ValueError("unknown DNS tool or arguments")

    def _metrics(self, phase: str, group: str) -> dict:
        groups = {}
        for window in self.backend.evidence["phases"][phase]["windows"]:
            buckets = {}
            for row in window["requests"]:
                name = "all" if group == "all" else f"{row['client']}/{row['destination']}"
                buckets.setdefault(name, []).append(row)
            for name, rows in buckets.items():
                misses = [row for row in rows if self.backend._missed(row)]
                successes = [row for row in rows if row["status"] == "ok"]
                groups.setdefault(name, []).append(
                    {
                        "requests": len(rows),
                        "misses": len(misses),
                        "timeouts": sum(row["status"] == "timeout" for row in rows),
                        "p95_ms": _p95([row["latency_ms"] for row in successes]),
                        "miss_examples": [row["id"] for row in misses[:3]],
                        "reply_examples": [row["id"] for row in successes[:3]],
                    }
                )
        return {
            "phase": phase,
            "group_by": group,
            "deadline_ms": DEADLINE_MS,
            "allowed_miss_fraction": self.backend.case.validation.threshold,
            "windows_to_violate": self.backend.case.validation.min_samples,
            "groups": groups,
        }

    def _routes(self, phase: str, node: str, prefix: str) -> dict:
        record = self.backend.evidence["phases"][phase]["routing"][node]
        return {
            "phase": phase,
            "node": node,
            "asn": self.backend.asn[node],
            "prefix": prefix,
            "bgp_paths": _route_paths(record["prefixes"][prefix]),
            "forwarding": {
                address: {
                    name: route[name] for name in ("dst", "gateway", "dev", "type") if name in route
                }
                for address, route in record["forwarding"].items()
                if prefix == BLOCK or address == VIPS[0]
            },
        }

    def _trace(self, ids: list[str]) -> dict:
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 6
            or any(not isinstance(name, str) or len(name) > 24 for name in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ValueError("provide distinct query IDs within the trace limit")
        queries = {
            row["id"]: _public_query(row) | {"phase": phase}
            for phase in PHASES
            for window in self.backend.evidence["phases"][phase]["windows"]
            for row in window["requests"]
            if row["id"] in ids
        }
        if queries.keys() != set(ids):
            raise ValueError("query ID was not observed")
        return {"queries": [queries[name] for name in ids]}

"""Public, bounded observations for the HTTP fabric."""

import math
from dataclasses import asdict
from typing import Any

from graynet.environments.fabric import FabricBackend, missed, percentile95
from graynet.environments.fabric_control import ControlPlaneBackend
from graynet.environments.fabric_dns import DnsFabricBackend
from graynet.environments.fabric_dns_cache import DnsCacheBackend
from graynet.environments.fabric_edge import EDGE_LINKS
from graynet.environments.fabric_http_body import HttpBodyBackend
from graynet.environments.fabric_pool import PoolFabricBackend
from graynet.environments.fabric_programming import ProgrammingBackend
from graynet.environments.fabric_replication import ReplicaFabricBackend
from graynet.environments.fabric_tcp_close import TcpCloseBackend
from graynet.environments.fabric_tcp_nat import TcpNatBackend
from graynet.tools.fabric_dns import DnsFabricTools
from graynet.tools.fabric_dns_cache import DnsCacheTools
from graynet.tools.fabric_pool import PoolFabricTools
from graynet.tools.fabric_replication import ReplicaFabricTools
from graynet.tools.fabric_transport import TransportTools
from graynet.tools.network import NetworkTools

GROUPS = ("service", "client_rack", "replica_rack", "replica")
PHASES = ("baseline", "incident")
MAX_TRACES = 12
MAX_PROBE_REQUESTS = 6
MAX_HTTP_PROBES = 8
SAMPLE_REQUESTS = 6
MAX_QUEUE_SAMPLES = 120
EDGE_PHASES = ("baseline", "earlier", "incident")


def _examples(rows: list[dict]) -> list[str]:
    by_pair = {(row["client_rack"], row["replica"]): row["id"] for row in rows}
    return list(by_pair.values())[:SAMPLE_REQUESTS]


class FabricTools(NetworkTools):
    """Expose workload and device observations without exposing fault controls."""

    def __init__(self, backend: FabricBackend):
        self.backend = backend
        self._probes = 0
        self.phases = EDGE_PHASES if backend.edge is not None else PHASES
        self.groups = (*GROUPS, "client_rack_replica") if backend.multisite else GROUPS
        super().__init__(
            backend.case.environment,
            lab_name=backend.LAB_NAME,
            workload_lock=backend.workload_lock,
            policy=backend.network.policy,
        )

    def definitions(self) -> list[dict[str, Any]]:
        """Describe the public input for each tool."""
        node = {"type": "string", "enum": sorted(self.policy.interfaces)}
        views = [
            "show_routes",
            "show_bgp",
            "show_interfaces",
            "queue_activity",
        ]
        phases = list(self.phases)
        if self.backend.edge is not None:
            views.extend(("route_history", "queue_history"))
        elif self.backend.multisite is not None:
            views.extend(("route_history", "queue_history"))
        specs = [
            ("network_inventory", "List devices, links, and services.", {}),
            (
                "request_metrics",
                "Compare HTTP latency, timeouts, and service requirements over measured windows.",
                {"phase": {"enum": phases}, "group_by": {"enum": ["all", *self.groups]}},
            ),
            (
                "trace_requests",
                "Find TCP handshakes and server processing for request IDs from any measurement phase."
                if self.backend.edge is not None or self.backend.multisite is not None
                else "Find observed TCP handshakes and processing for request IDs from incident metrics.",
                {
                    "request_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": MAX_TRACES,
                        "uniqueItems": True,
                    }
                },
            ),
            (
                "http_probe",
                "Send one to six fresh HTTP requests between a managed client and replica. Returns "
                "latency, TCP path observations, and available server processing time.",
                {
                    "client": {"type": "string", "enum": sorted(self.backend.clients)},
                    "replica": {"type": "string", "enum": sorted(self.backend.replicas)},
                    "count": {"type": "integer", "minimum": 1, "maximum": MAX_PROBE_REQUESTS},
                },
            ),
            (
                "device_observations",
                "Inspect routes, BGP peers, interface counters, or recorded device telemetry.",
                {"node": node, "view": {"enum": views}},
            ),
        ]
        if self.backend.edge is not None:
            specs.append(
                (
                    "queue_timeline",
                    "Inspect timestamped queue samples for one device and window.",
                    {
                        "node": node,
                        "phase": {"enum": phases},
                        "window": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": self.backend.case.validation.min_samples,
                        },
                    },
                )
            )
        if self.backend.multisite is not None:
            specs.append(
                (
                    "service_workers",
                    "Read request stage and completion counters for one service replica.",
                    {
                        "replica": {"enum": sorted(self.backend.replicas)},
                        "phase": {"enum": phases},
                    },
                )
            )
        return [
            {
                "name": name,
                "description": description,
                "annotations": {"readOnlyHint": name != "http_probe"},
                "inputSchema": {
                    "type": "object",
                    "properties": properties,
                    "required": list(properties),
                    "additionalProperties": False,
                },
            }
            for name, description, properties in specs
        ]

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Execute only the fabric's published read-only operations."""
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        if name == "network_inventory" and not arguments:
            return {
                "context": self.inventory,
                "hosts": {name: asdict(host) for name, host in self.backend.hosts.items()},
                "spines": sorted(self.backend.spines),
                "links": self.backend.links,
            }
        if name == "request_metrics" and set(arguments) == {"phase", "group_by"}:
            phase, group = arguments["phase"], arguments["group_by"]
            if phase not in self.phases or group not in ("all", *self.groups):
                raise ValueError("unknown request phase or grouping")
            return self._metrics(phase, group)
        if name == "trace_requests" and set(arguments) == {"request_ids"}:
            return self._traces(arguments["request_ids"])
        if name == "http_probe" and set(arguments) == {"client", "replica", "count"}:
            return self._probe(**arguments)
        if name == "device_observations" and set(arguments) == {"node", "view"}:
            return self._device(arguments["node"], arguments["view"])
        if (
            name == "service_workers"
            and self.backend.multisite is not None
            and set(arguments) == {"replica", "phase"}
        ):
            return self._workers(**arguments)
        if (
            name == "queue_timeline"
            and self.backend.edge is not None
            and set(arguments) == {"node", "phase", "window"}
        ):
            return self._queue_timeline(**arguments)
        raise ValueError("unknown tool or unexpected arguments")

    def _metrics(self, phase: str, group: str) -> dict:
        windows = self.backend.evidence["phases"][phase]["windows"]
        limit = self.backend.limit_ms
        groups = {}
        for window in windows:
            buckets: dict[str, list[dict]] = {}
            for row in window["requests"]:
                if group == "client_rack_replica":
                    key = f"{row['client_rack']}/{row['replica']}"
                else:
                    key = "all" if group == "all" else row[group]
                buckets.setdefault(key, []).append(row)
            for key, rows in sorted(buckets.items()):
                failures = [row for row in rows if missed(row, limit)]
                successful = [row for row in rows if row["status"] == "ok"]
                good = [row for row in successful if not missed(row, limit)]
                groups.setdefault(key, []).append(
                    {
                        "requests": len(rows),
                        "misses": len(failures),
                        "timeouts": sum(row["status"] == "timeout" for row in rows),
                        "completed_p95_ms": percentile95([row["latency_ms"] for row in successful])
                        if successful
                        else None,
                        "miss_examples": _examples(failures),
                        "healthy_examples": _examples(good),
                    }
                )
        return {
            "phase": phase,
            "group_by": group,
            "deadline_ms": limit,
            "allowed_miss_fraction": self.backend.case.validation.threshold,
            **(
                {
                    "windows_to_violate": math.ceil(
                        len(windows) * self.backend.case.validation.min_affected_fraction
                    )
                }
                if self.backend.edge is not None or self.backend.multisite is not None
                else {}
            ),
            "groups": groups,
        }

    def _traces(self, request_ids: list[str]) -> dict:
        if (
            not isinstance(request_ids, list)
            or not 1 <= len(request_ids) <= MAX_TRACES
            or any(not isinstance(item, str) or len(item) > 16 for item in request_ids)
            or len(set(request_ids)) != len(request_ids)
        ):
            raise ValueError("provide distinct request IDs within the trace limit")
        if self.backend.edge is not None or self.backend.multisite is not None:
            return self._trace_history(request_ids)
        data = self.backend.evidence["phases"]["incident"]
        rows = {row["id"]: row for row in self.backend.rows("incident")}
        if not set(request_ids) <= rows.keys():
            raise ValueError("one or more request IDs were not observed during the incident")
        return {
            "deadline_ms": self.backend.limit_ms,
            "requests": [
                {
                    **self._public_request(rows[key]),
                    "processing_ms": data["replica_logs"][rows[key]["replica"]].get(key),
                }
                for key in request_ids
            ],
        }

    def _trace_history(self, request_ids: list[str]) -> dict:
        wanted = set(request_ids)
        requests = {}
        for name in self.phases:
            phase = self.backend.evidence["phases"][name]
            for index, window in enumerate(phase["windows"], 1):
                for row in window["requests"]:
                    if row["id"] in wanted:
                        requests[row["id"]] = {
                            **self._public_request(row),
                            "phase": name,
                            "window": index,
                            "processing_ms": phase["replica_logs"][row["replica"]].get(row["id"]),
                        }
        if requests.keys() != wanted:
            raise ValueError("one or more request IDs were not observed in the measurement phases")
        return {
            "deadline_ms": self.backend.limit_ms,
            "requests": [requests[key] for key in request_ids],
        }

    def _probe(self, client: str, replica: str, count: int) -> dict:
        if (
            not isinstance(client, str)
            or client not in self.backend.clients
            or not isinstance(replica, str)
            or replica not in self.backend.replicas
            or type(count) is not int
            or not 1 <= count <= MAX_PROBE_REQUESTS
        ):
            raise ValueError("choose a managed client, replica, and one to six requests")
        if self._probes >= MAX_HTTP_PROBES:
            raise ValueError("HTTP probe budget exhausted")
        self._probes += 1
        result = self.backend.probe_http(client, replica, count)
        return {**result, "requests": [self._public_request(row) for row in result["requests"]]}

    @staticmethod
    def _public_request(row: dict) -> dict:
        return {
            **row,
            "path_observations": [
                {field: value for field, value in observation.items() if field != "time"}
                for observation in row["path_observations"]
            ],
        }

    def _device(self, node: str, view: str) -> dict:
        if not isinstance(node, str) or node not in self.policy.interfaces:
            raise ValueError("node is not a managed device")
        if view == "show_routes":
            argv = (
                ["vtysh", "-c", "show ip route json"]
                if node in self.policy.routers
                else ["ip", "-j", "route", "show"]
            )
        elif view == "show_bgp":
            if node not in self.policy.routers:
                raise ValueError("BGP observations require a router")
            argv = ["vtysh", "-c", "show bgp ipv4 unicast summary json"]
        elif view == "show_interfaces":
            argv = ["ip", "-j", "-s", "link", "show"]
        elif view == "queue_activity":
            interfaces = self.policy.interfaces[node]
            return {
                "node": node,
                "windows": [
                    {
                        key: counters
                        for key, counters in window["queues"].items()
                        if key in {f"{node}:{interface}" for interface in interfaces}
                    }
                    for window in self.backend.evidence["phases"]["incident"]["windows"]
                ],
            }
        elif view == "route_history" and (self.backend.edge or self.backend.multisite):
            if node not in self.policy.routers:
                raise ValueError("route history requires a router")
            return {
                "node": node,
                "phases": {
                    phase: self.backend.evidence["phases"][phase]["selected_routes"][node]
                    for phase in self.phases
                },
            }
        elif view == "queue_history" and self.backend.multisite is not None:
            ports = {
                link: rate
                for link, rate in self.backend.multisite.ports.items()
                if link.startswith(node + ":")
            }
            return {
                "node": node,
                "phases": {
                    phase: [
                        {
                            link: {
                                **window["queues"][link],
                                "capacity_mbps": rate,
                                "transmitted_mbps": round(
                                    8e-6
                                    * window["queues"][link]["bytes"]
                                    / window["duration_seconds"],
                                    2,
                                ),
                            }
                            for link, rate in ports.items()
                        }
                        for window in self.backend.evidence["phases"][phase]["windows"]
                    ]
                    for phase in self.phases
                },
            }
        elif view == "queue_history" and self.backend.edge is not None:
            return {
                "node": node,
                "phases": {
                    phase: [
                        {
                            link: {
                                **window["queues"][link],
                                "transmitted_mbps": round(
                                    8e-6
                                    * window["queues"][link]["bytes"]
                                    / (window["end_time"] - window["start_time"]),
                                    2,
                                ),
                                "offered_bulk_mbps": round(
                                    8e-6
                                    * window["bulk_bytes"][link]
                                    / (window["end_time"] - window["start_time"]),
                                    2,
                                ),
                                "capacity_mbps": EDGE_LINKS[node],
                                "max_backlog_bytes": max(
                                    (sample["backlog_bytes"] for sample in samples), default=0
                                ),
                                "nonempty_samples": sum(
                                    sample["backlog_bytes"] > 0 for sample in samples
                                ),
                                "sample_count": len(samples),
                            }
                            for link, samples in window["queue_samples"].items()
                            if link.startswith(f"{node}:")
                        }
                        for window in self.backend.evidence["phases"][phase]["windows"]
                    ]
                    for phase in EDGE_PHASES
                },
            }
        else:
            raise ValueError("unknown device view")
        return super().call("run_command", {"node": node, "argv": argv})

    def _workers(self, replica: str, phase: str) -> dict:
        if not isinstance(replica, str) or replica not in self.backend.replicas:
            raise ValueError("choose a managed service replica")
        if phase not in self.phases:
            raise ValueError("choose a public measurement phase")
        return {
            "replica": replica,
            "phase": phase,
            "windows": [
                window["workers"][replica]
                for window in self.backend.evidence["phases"][phase]["windows"]
            ],
        }

    def _queue_timeline(self, node: str, phase: str, window: int) -> dict:
        if (
            not isinstance(node, str)
            or node not in self.policy.routers
            or phase not in EDGE_PHASES
            or type(window) is not int
            or not 1 <= window <= self.backend.case.validation.min_samples
        ):
            raise ValueError("choose a router, measurement phase, and one-based window number")
        data = self.backend.evidence["phases"][phase]["windows"][window - 1]
        return {
            "node": node,
            "phase": phase,
            "window": window,
            "queues": {
                link: samples[
                    :: max(1, (len(samples) + MAX_QUEUE_SAMPLES - 1) // MAX_QUEUE_SAMPLES)
                ]
                for link, samples in data["queue_samples"].items()
                if link.startswith(f"{node}:")
            },
        }


def create_fabric_tools(
    backend: FabricBackend
    | PoolFabricBackend
    | DnsFabricBackend
    | DnsCacheBackend
    | ReplicaFabricBackend
    | TcpCloseBackend
    | TcpNatBackend
    | HttpBodyBackend,
) -> NetworkTools:
    """Select the public observation contract for the active fabric."""
    if isinstance(backend, PoolFabricBackend):
        return PoolFabricTools(backend)
    if isinstance(backend, DnsFabricBackend):
        return DnsFabricTools(backend)
    if isinstance(backend, DnsCacheBackend):
        return DnsCacheTools(backend)
    if isinstance(backend, ReplicaFabricBackend):
        return ReplicaFabricTools(backend)
    if isinstance(backend, (TcpCloseBackend, TcpNatBackend, HttpBodyBackend)):
        return TransportTools(backend)
    if isinstance(backend, ControlPlaneBackend):
        from graynet.tools.fabric_control import ControlPlaneTools

        return ControlPlaneTools(backend)
    if isinstance(backend, ProgrammingBackend):
        from graynet.environments.fabric_health import HealthFeedbackBackend
        from graynet.environments.fabric_health_queue import HealthQueueBackend
        from graynet.environments.fabric_operations import OperationsBackend
        from graynet.tools.fabric_health import HealthFeedbackTools
        from graynet.tools.fabric_health_queue import HealthQueueTools
        from graynet.tools.fabric_operations import OperationsTools
        from graynet.tools.fabric_programming import ProgrammingTools

        if isinstance(backend, OperationsBackend):
            return OperationsTools(backend)
        if isinstance(backend, HealthQueueBackend):
            return HealthQueueTools(backend)
        if isinstance(backend, HealthFeedbackBackend):
            return HealthFeedbackTools(backend)
        return ProgrammingTools(backend)
    if isinstance(backend, FabricBackend):
        return FabricTools(backend)
    raise TypeError("expected a fabric backend")

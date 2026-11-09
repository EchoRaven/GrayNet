"""Read only request, connection and router observations for the query fabric."""

from graynet.environments.fabric_pool import DEADLINE_MS, PoolFabricBackend, _p95
from graynet.tools.network import NetworkTools

PHASES = ("baseline", "incident")
HISTORY = ("baseline", "warmup", "incident")


class PoolFabricTools(NetworkTools):
    """Show measurements without exposing the chosen reuse policy or trigger."""

    def __init__(self, backend: PoolFabricBackend) -> None:
        self.backend = backend
        super().__init__(
            backend.case.environment,
            lab_name=backend.LAB_NAME,
            workload_lock=backend.workload_lock,
            policy=backend.network.policy,
        )

    def definitions(self) -> list[dict]:
        """Describe the public operations shared by all pool cases."""
        site = {"type": "string", "enum": sorted(self.backend.sites)}
        history = {"type": "string", "enum": list(HISTORY)}
        specs = (
            ("network_inventory", "List sites, query endpoints and network links.", {}),
            (
                "request_metrics",
                "Read query deadline misses and latency by site or for the whole service.",
                {"phase": {"enum": list(PHASES)}, "group_by": {"enum": ["all", "site"]}},
            ),
            (
                "connection_history",
                "Read ordered query completions, connection ports and captured response paths.",
                {"site": site, "phase": history},
            ),
            (
                "path_history",
                "Read routing, capacity, queue counters and response path counts in an interval.",
                {"site": site, "phase": history},
            ),
        )
        return [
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
        """Return only the bounded public projection of the observations."""
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        if name == "network_inventory" and not arguments:
            return {
                "context": self.inventory,
                "sites": {
                    label: {
                        "client": site.client,
                        "service": site.server,
                        "router": site.leaf,
                        "links": [f"{node}:{interface}" for node, interface in site.links.items()],
                    }
                    for label, site in self.backend.sites.items()
                },
                "links": [
                    row["endpoints"] for row in self.backend.network.topology["topology"]["links"]
                ],
            }
        if name == "request_metrics" and set(arguments) == {"phase", "group_by"}:
            phase, group = arguments["phase"], arguments["group_by"]
            if phase not in PHASES or group not in ("all", "site"):
                raise ValueError("choose a measurement phase and grouping")
            return self._metrics(phase, group)
        if name in ("connection_history", "path_history") and set(arguments) == {"site", "phase"}:
            site, phase = arguments["site"], arguments["phase"]
            if not isinstance(site, str) or site not in self.backend.sites or phase not in HISTORY:
                raise ValueError("choose a managed site and measurement interval")
            return (
                self._connections(site, phase)
                if name == "connection_history"
                else self._paths(site, phase)
            )
        raise ValueError("unknown pool tool or arguments")

    def _metrics(self, phase: str, group: str) -> dict:
        samples = self.backend.evidence["phases"][phase]["samples"]
        if group == "site":
            groups = {
                name: [
                    {key: window[key] for key in ("requests", "misses", "p95_ms")}
                    for window in windows
                ]
                for name, windows in samples.items()
            }
        else:
            groups = {"all": []}
            for windows in zip(*samples.values(), strict=True):
                latencies = [
                    (row["ended"] - wave["scheduled"]) * 1000
                    for window in windows
                    for wave in window["waves"]
                    for row in wave["queries"]
                ]
                groups["all"].append(
                    {
                        "requests": len(latencies),
                        "misses": sum(ms > DEADLINE_MS for ms in latencies),
                        "p95_ms": _p95(latencies),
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

    def _connections(self, site: str, phase: str) -> dict:
        result = {"site": site, "phase": phase}
        if phase == "warmup":
            ports = self.backend.evidence["incident_connections"]["links"][site]
            rows = self.backend.evidence["incident_warmup"]["queries"][site]
            return result | {
                "completions": [
                    {
                        "port": row["port"],
                        "initial_path": ports[row["port"]],
                        "elapsed_ms": round((row["ended"] - row["started"]) * 1000, 2),
                    }
                    for row in rows
                ]
            }
        windows = self.backend.evidence["phases"][phase]["samples"][site]
        return result | {
            "windows": [
                [
                    {
                        "wave": index + 1,
                        "completions": [
                            {
                                "port": row["port"],
                                "paths": row["observed_paths"],
                                "elapsed_ms": round((row["ended"] - row["started"]) * 1000, 2),
                                "end_to_end_ms": round(
                                    (row["ended"] - wave["scheduled"]) * 1000, 2
                                ),
                            }
                            for row in wave["queries"]
                        ],
                    }
                    for index, wave in enumerate(window["waves"])
                    if index in (0, 1, len(window["waves"]) - 1)
                ]
                for window in windows
            ]
        }

    def _paths(self, site: str, phase: str) -> dict:
        backend = self.backend
        links = [f"{node}:{port}" for node, port in backend.sites[site].links.items()]
        if phase == "warmup":
            data = backend.evidence["incident_warmup"]
            counts = []
        else:
            data = backend.evidence["phases"][phase]
            counts = [row["paths"] for row in data["samples"][site]]
        forwarding = [
            {
                "destination": row["dst"],
                "next_hops": [
                    {"gateway": hop.get("gateway"), "interface": hop.get("dev")}
                    for hop in row.get("nexthops", [row])
                ],
            }
            for row in data["routes"][site]
        ]
        counters = {}
        for link in links:
            before, after = (data[key][link] for key in ("queues_before", "queues_after"))
            counters[link] = {
                "capacity_mbps": after["capacity_mbps"],
                "bytes": after["bytes"] - before["bytes"],
                "drops": after["drops"] - before["drops"],
                "backlog_bytes": after["backlog"],
            }
        return {
            "site": site,
            "phase": phase,
            "forwarding": forwarding,
            "links": counters,
            "response_path_counts": counts,
        }

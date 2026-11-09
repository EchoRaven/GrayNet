"""Read routing, process and maintenance observations from the HTTP fabric."""

from graynet.environments.fabric_control import CONTROL_PHASES, ControlPlaneBackend
from graynet.environments.fabric_multisite import SITES
from graynet.tools.fabric import FabricTools


class ControlPlaneTools(FabricTools):
    """Expose the management and forwarding records without fault controls."""

    def __init__(self, backend: ControlPlaneBackend) -> None:
        super().__init__(backend)
        self.phases = CONTROL_PHASES

    def definitions(self) -> list[dict]:
        """Describe observations with the same schema in every case."""
        tools = [tool for tool in super().definitions() if tool["name"] != "service_workers"]
        for tool in tools:
            if tool["name"] == "device_observations":
                tool["inputSchema"]["properties"]["view"] = {
                    "enum": ["show_interfaces", "queue_activity", "queue_history"]
                }
        for name, description, properties in (
            (
                "control_history",
                "Compare peer and forwarding snapshots on a spine, or process "
                "state and interface carrier on a border router.",
                {"node": {"enum": self._monitored_nodes()}},
            ),
            (
                "maintenance_history",
                "Read maintenance requests and dispatch receipts for a site.",
                {"site": {"enum": list(SITES)}},
            ),
            (
                "collector_history",
                "Read the regular monitoring polls and the last record each collector received.",
                {"site": {"enum": list(SITES)}},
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

    @staticmethod
    def _monitored_nodes() -> list[str]:
        return [
            f"{site}-{role}{number}" for site in SITES for role in ("s", "b") for number in (1, 2)
        ]

    def call(self, name: str, arguments: dict) -> dict:
        """Dispatch to read-only measurements and bounded probes."""
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        if name == "control_history" and set(arguments) == {"node"}:
            node = arguments["node"]
            if node not in self._monitored_nodes():
                raise ValueError("choose a spine or border router")
            return self._history(node)
        if name == "maintenance_history" and set(arguments) == {"site"}:
            site = arguments["site"]
            if site not in SITES:
                raise ValueError("choose a managed site")
            end = self.backend.evidence["phases"]["incident"]["windows"][-1]["end_time"]
            events = [
                event
                for event in self.backend.evidence["change_events"]
                if event.get("site", event.get("requested_site")) == site and event["time"] <= end
            ]
            return {"site": site, "events": events}
        if name == "collector_history" and set(arguments) == {"site"}:
            site = arguments["site"]
            if site not in SITES:
                raise ValueError("choose a managed site")
            return {
                "site": site,
                "phases": {
                    phase: [
                        window["collector"][site]
                        for window in self.backend.evidence["phases"][phase]["windows"]
                    ]
                    for phase in self.phases
                },
            }
        if name == "service_workers":
            raise ValueError("unknown control plane tool")
        if name == "device_observations" and arguments.get("view") not in (
            "show_interfaces",
            "queue_activity",
            "queue_history",
        ):
            raise ValueError("choose interfaces or queue observations")
        return super().call(name, arguments)

    def _device(self, node: str, view: str) -> dict:
        if view != "queue_history":
            return super()._device(node, view)
        if not isinstance(node, str) or node not in self.policy.interfaces:
            raise ValueError("choose a managed device")
        ports = {
            key: rate
            for key, rate in self.backend.multisite.ports.items()
            if key.startswith(node + ":")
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
                                / (window["end_time"] - window["start_time"]),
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

    def _history(self, node: str) -> dict:
        records = {}
        for phase in self.phases:
            windows = self.backend.evidence["phases"][phase]["windows"]
            records[phase] = []
            for window in windows:
                data = window["control"]
                entry = {"time": data["observed_at"]}
                if node in data["sessions"]:
                    entry["session"] = data["sessions"][node]
                    entry["forwarding"] = [
                        {
                            field: row[field]
                            for field in ("dst", "gateway", "dev", "nexthops")
                            if field in row
                        }
                        for row in data["rib"][node]
                    ]
                else:
                    entry["routing_process"] = data["processes"][node]
                    entry["carrier"] = data["carrier"][node]
                records[phase].append(entry)
        return {"node": node, "phases": records}

    @staticmethod
    def _public_request(row: dict) -> dict:
        data = FabricTools._public_request(row)
        first = min((hit["time"] for hit in row["path_observations"]), default=0)
        for hit, original in zip(data["path_observations"], row["path_observations"], strict=True):
            hit["offset_ms"] = round((original["time"] - first) * 1000, 2)
        return data

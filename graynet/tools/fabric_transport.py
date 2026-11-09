"""Read measured requests, device captures, and service TCP state."""

from collections import defaultdict
from statistics import median

from graynet.environments.fabric_http_body import DEADLINE_MS as BODY_DEADLINE_MS
from graynet.environments.fabric_http_body import HttpBodyBackend
from graynet.environments.fabric_tcp_close import DEADLINE_MS, TcpCloseBackend, misses
from graynet.environments.fabric_tcp_nat import TcpNatBackend
from graynet.tools.network import NetworkTools

PHASES = ("baseline", "incident")
GROUPS = ("all", "client_replica")
MAX_HEADERS = 80


class TransportTools(NetworkTools):
    """Return filtered operational records without showing fault controls."""

    def __init__(self, backend: TcpCloseBackend | TcpNatBackend | HttpBodyBackend) -> None:
        self.backend = backend
        self.deadline_ms = BODY_DEADLINE_MS if isinstance(backend, HttpBodyBackend) else DEADLINE_MS
        if isinstance(backend, (TcpNatBackend, HttpBodyBackend)):
            self.clients = backend.clients
            self.replicas = backend.replicas
            self.groups = (*GROUPS, "client_replica_method")
            if isinstance(backend, HttpBodyBackend):
                self.groups = (*self.groups, "client_replica_method_size")
        else:
            self.clients = (backend.previous, backend.current, *backend.observers)
            self.replicas = (backend.service, backend.alternate)
            self.groups = GROUPS
        super().__init__(
            backend.case.environment,
            lab_name=backend.LAB_NAME,
            workload_lock=backend.workload_lock,
            policy=backend.network.policy,
        )

    def definitions(self) -> list[dict]:
        """Describe the available record types and their query filters."""
        phase = {"enum": list(PHASES)}
        window = {
            "type": "integer",
            "minimum": 1,
            "maximum": self.backend.case.validation.min_samples,
        }
        replica = {"enum": list(self.replicas)}
        specs = (
            ("network_inventory", "List client workers, replicas, and observation points.", {}),
            (
                "request_metrics",
                "Compare measured request outcomes by window.",
                {"phase": phase, "group_by": {"enum": list(self.groups)}},
            ),
            (
                "connection_samples",
                "Read the HTTP outcomes and socket tuples for a client and replica.",
                {
                    "phase": phase,
                    "window": window,
                    "client": {"enum": list(self.clients)},
                    "replica": replica,
                },
            ),
            (
                "socket_states",
                "Read the replica socket table shortly before a request window.",
                {"phase": phase, "window": window, "replica": replica},
            ),
            (
                "packet_headers",
                "Read captured TCP headers for one source port and replica at one device.",
                {
                    "phase": phase,
                    "window": window,
                    "replica": replica,
                    "device": {"enum": list(self.backend.collectors)},
                    "client_port": {"type": "integer", "minimum": 1, "maximum": 65535},
                },
            ),
            (
                "translation_counters",
                "Read the count of replies that failed connection tracking at one translator.",
                {
                    "phase": phase,
                    "device": {
                        "enum": list(self.backend.translators)
                        if isinstance(self.backend, TcpNatBackend)
                        else []
                    },
                },
            ),
            (
                "socket_calls",
                "Read recorded server socket write and shutdown calls for a client port.",
                {
                    "phase": phase,
                    "window": window,
                    "replica": replica,
                    "client": {"enum": list(self.clients)},
                    "client_port": {"type": "integer", "minimum": 1, "maximum": 65535},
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
            if name != "socket_states" or isinstance(self.backend, TcpCloseBackend)
            if name != "translation_counters" or isinstance(self.backend, TcpNatBackend)
            if name != "socket_calls" or isinstance(self.backend, HttpBodyBackend)
        ]

    def call(self, name: str, arguments: dict) -> dict:
        """Read a bounded part of the recorded network observations."""
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in self.definitions()}
        fields = schemas.get(name)
        if fields is None or not isinstance(arguments, dict) or set(arguments) != set(fields):
            raise ValueError("unknown TCP observation or invalid arguments")
        for key, field in fields.items():
            value = arguments[key]
            if "enum" in field and value not in field["enum"]:
                raise ValueError(f"invalid {key}")
            if "minimum" in field and (
                type(value) is not int or not field["minimum"] <= value <= field["maximum"]
            ):
                raise ValueError(f"invalid {key}")
        backend = self.backend
        if name == "network_inventory":
            inventory = {
                "clients": list(self.clients),
                "replicas": {
                    node: {"address": backend.hosts[node].address, "rack": backend.hosts[node].rack}
                    for node in self.replicas
                },
                "observation_points": list(backend.collectors),
            }
            if isinstance(backend, TcpNatBackend):
                inventory.update(
                    translators=list(backend.translators), service_addresses=backend.virtual
                )
            elif isinstance(backend, TcpCloseBackend):
                inventory.update(gateway=backend.previous, shared_address=backend.address)
            return inventory
        windows = backend.evidence["phases"][arguments["phase"]]["windows"]
        if name == "request_metrics":
            return self._metrics(windows, **arguments)
        if name == "translation_counters":
            return {
                **arguments,
                "invalid_replies": [
                    window["invalid_replies"][arguments["device"]] for window in windows
                ],
            }
        window = windows[arguments["window"] - 1]
        replica = arguments["replica"]
        if name == "connection_samples":
            rows = [
                row
                for row in (*window.get("previous", ()), *window["requests"])
                if row["client"] == arguments["client"] and row["replica"] == replica
            ]
            return {**arguments, "requests": rows}
        if name == "socket_states":
            return {**arguments, "sockets": window["sockets"][replica]}
        if name == "socket_calls":
            peer = backend.hosts[arguments["client"]].address
            return {
                **arguments,
                "calls": [
                    row
                    for row in window["socket_calls"][replica]
                    if row["peer"] == peer and row["peer_port"] == arguments["client_port"]
                ],
            }
        addresses = {backend.hosts[replica].address}
        if isinstance(backend, TcpNatBackend):
            addresses.add(backend.virtual[replica])
        port = arguments["client_port"]
        rows = [
            row
            for row in window["packets"]
            if row["device"] == arguments["device"]
            and (
                (row["source"] in addresses and row["destination_port"] == port)
                or (row["destination"] in addresses and row["source_port"] == port)
            )
        ]
        return {**arguments, "headers": rows[:MAX_HEADERS], "truncated": len(rows) > MAX_HEADERS}

    def _metrics(self, windows: list[dict], *, phase: str, group_by: str) -> dict:
        groups = defaultdict(list)
        for window in windows:
            buckets = defaultdict(list)
            for row in window["requests"]:
                key = "all" if group_by == "all" else f"{row['client']}/{row['replica']}"
                if group_by in ("client_replica_method", "client_replica_method_size"):
                    key += f"/{row['method']}"
                if group_by == "client_replica_method_size":
                    key += f"/{row['bytes']}"
                buckets[key].append(row)
            for key, rows in buckets.items():
                groups[key].append(
                    {
                        "requests": len(rows),
                        "misses": sum(row["missed"] for row in rows)
                        if isinstance(self.backend, HttpBodyBackend)
                        else sum(map(misses, rows)),
                        "median_ms": median(row["latency_ms"] for row in rows),
                    }
                )
        return {
            "phase": phase,
            "group_by": group_by,
            "deadline_ms": self.deadline_ms,
            "allowed_miss_fraction": self.backend.case.validation.threshold,
            "windows_to_violate": len(windows),
            "groups": dict(groups),
        }

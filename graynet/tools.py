"""Evaluator-side network tools, with argument validation before Docker access."""

from datetime import datetime, timezone
import json
from pathlib import Path
import socketserver
import threading
import time
from typing import Any, Callable

from graynet.containerlab import _command
from graynet.network import DiagnosticPolicy

MANAGED_INTERFACES = {
    "r1": ("eth1", "eth2", "eth3", "eth4"),
    "r2": ("eth1", "eth2", "eth3", "eth4"),
    "user-client": ("eth1",),
    "user-server": ("eth1",),
}
PUBLIC_ADDRESSES = {
    "10.1.0.1", "10.1.0.2", "10.2.0.1", "10.2.0.2", "10.3.0.1", "10.4.0.1",
    "10.12.0.1", "10.12.0.2", "10.12.1.1", "10.12.1.2",
}
FRR_SHOW_COMMANDS = {
    "show bgp ipv4 unicast summary json", "show bgp ipv4 unicast json",
    "show ip route json", "show interface json",
}
DEFAULT_POLICY = DiagnosticPolicy(MANAGED_INTERFACES, frozenset({"r1", "r2"}), frozenset(PUBLIC_ADDRESSES), "user-client", "10.2.0.2")


def validate_command(node: str, argv: list[str], policy: DiagnosticPolicy = DEFAULT_POLICY) -> None:
    """No shell, files, processes, management network, or config changes."""
    if node not in policy.interfaces:
        raise ValueError("node is not a managed device")
    if not isinstance(argv, list) or not argv or any(not isinstance(part, str) for part in argv):
        raise ValueError("argv must be a nonempty list of strings")
    allowed = argv in (["ip", "-j", "addr", "show"], ["ip", "-j", "route", "show"], ["ss", "-tin"])
    if argv[:4] == ["ip", "-j", "-s", "link"]:
        allowed = argv == ["ip", "-j", "-s", "link", "show"] or (
            len(argv) == 7 and argv[4:6] == ["show", "dev"] and argv[6] in policy.interfaces[node]
        )
    if argv[:3] == ["ip", "route", "get"]:
        allowed = len(argv) == 4 and argv[3] in policy.addresses
    if argv[:5] == ["tc", "-s", "qdisc", "show", "dev"]:
        allowed = len(argv) == 6 and argv[5] in policy.interfaces[node]
    if argv[:2] == ["vtysh", "-c"]:
        allowed = node in policy.routers and len(argv) == 3 and argv[2] in FRR_SHOW_COMMANDS
    if argv[:1] == ["ping"]:
        allowed = len(argv) == 6 and argv[:5] == ["ping", "-c", "3", "-W", "1"] and argv[5] in policy.addresses
    if not allowed:
        raise ValueError("command is not an allowed read-only network operation")


def tool_definitions(policy: DiagnosticPolicy = DEFAULT_POLICY) -> list[dict[str, Any]]:
    return [
        {
            "name": "network_inventory",
            "description": "Read the operational topology, service expectation, and available diagnostic commands.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "run_command",
            "description": (
                "Run an allowed network command on any managed device. argv is an argument array, not a shell. "
                "Supported: ip -j addr show; ip -j route show; ip -j -s link show [dev ethN]; "
                "ip route get ADDRESS; tc -s qdisc show dev ethN; ss -tin; ping -c 3 -W 1 ADDRESS; "
                "on either router, vtysh -c with show bgp ipv4 unicast summary json, "
                "show bgp ipv4 unicast json, show ip route json, or show interface json."
            ),
            "inputSchema": {
                "type": "object", "properties": {
                    "node": {"type": "string", "enum": list(policy.interfaces)},
                    "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8},
                }, "required": ["node", "argv"], "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "throughput_probe",
            "description": (
                "Measure receiver-side TCP throughput on the operational service path for three seconds. "
                "The probe uses the standard service workload and is serialized with monitoring "
                "so a second test flow does not create its own slowdown."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True},
        },
    ]


class NetworkTools:
    def __init__(
        self, inventory: str, *, lab_name: str, workload_lock: threading.Lock,
        executor: Callable[..., Any] = _command,
        policy: DiagnosticPolicy = DEFAULT_POLICY,
    ) -> None:
        self.inventory = inventory
        self.lab_name = lab_name
        self.workload_lock = workload_lock
        self.executor = executor
        self.policy = policy

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        if name == "network_inventory" and not arguments:
            return {"context": self.inventory, "commands": tool_definitions(self.policy)[1]["description"]}
        if name == "throughput_probe" and not arguments:
            with self.workload_lock:
                result = self.executor([
                    "docker", "exec", f"clab-{self.lab_name}-{self.policy.client}",
                    "iperf3", "-c", self.policy.server_ip, "-t", "3", "-J",
                ], timeout=15)
            data = json.loads(result.stdout)
            if "error" in data:
                raise RuntimeError("service throughput probe failed")
            return {"throughput_mbps": data["end"]["sum_received"]["bits_per_second"] / 1e6}
        if name == "run_command" and set(arguments) == {"node", "argv"}:
            node, argv = arguments["node"], arguments["argv"]
            if not isinstance(node, str):
                raise ValueError("node must be a string")
            validate_command(node, argv, self.policy)
            result = self.executor([
                "docker", "exec", f"clab-{self.lab_name}-{node}", *argv,
            ], timeout=12, check=False)
            return {"stdout": result.stdout[:24000], "stderr": result.stderr[:2000], "exit_code": result.returncode}
        raise ValueError("unknown tool or unexpected arguments")


class ToolBroker:
    """Small MCP endpoint over a per-run Unix socket, never exposed on TCP."""

    def __init__(self, tools: NetworkTools, *, max_calls: int, timeout_seconds: int) -> None:
        self.tools = tools
        self.max_calls = max_calls
        self.deadline = time.monotonic() + timeout_seconds
        self.trace: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._operation_lock = threading.Lock()
        self._calls = 0
        self.server: socketserver.UnixStreamServer | None = None
        self.thread: threading.Thread | None = None

    def dispatch(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        if "id" not in message:
            return None
        response = {"jsonrpc": "2.0", "id": message["id"]}
        method = message.get("method")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return {**response, "error": {"code": -32602, "message": "Invalid parameters"}}
        if method == "initialize":
            version = params.get("protocolVersion")
            if version not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
                version = "2025-03-26"
            result = {"protocolVersion": version, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "network-diagnostics", "version": "0.1.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tool_definitions(self.tools.policy)}
        elif method == "tools/call":
            started = time.monotonic()
            entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "tool": params.get("name"),
                     "arguments": params.get("arguments", {})}
            try:
                # Bound concurrent probes; shutdown rejects queued operations
                # before they can reach the managed network.
                with self._operation_lock:
                    if time.monotonic() >= self.deadline:
                        raise TimeoutError("diagnostic time budget exhausted")
                    if self._calls >= self.max_calls:
                        raise RuntimeError("diagnostic tool budget exhausted")
                    self._calls += 1
                    output = self.tools.call(params.get("name"), params.get("arguments", {}))
                entry.update(status="completed", result=output)
                result = {"content": [{"type": "text", "text": json.dumps(output)}], "isError": False}
            except Exception as exc:
                # Never serialize privileged exception details, which may contain private host paths.
                error = str(exc) if isinstance(exc, (ValueError, TimeoutError)) else "network operation failed or tool budget exhausted"
                entry.update(status="error", error=error)
                result = {"content": [{"type": "text", "text": error}], "isError": True}
            entry["duration_seconds"] = time.monotonic() - started
            with self._lock:
                self.trace.append(entry)
        else:
            return {**response, "error": {"code": -32601, "message": "Method not found"}}
        return {**response, "result": result}

    def start(self, path: Path) -> None:
        broker = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(20)
                raw = self.rfile.readline(65537)
                if len(raw) > 65536:
                    return
                try:
                    response = broker.dispatch(json.loads(raw))
                except (ValueError, RecursionError):
                    response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                if response is not None:
                    self.wfile.write(json.dumps(response).encode() + b"\n")

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = False
            block_on_close = True

        self.server = Server(str(path), Handler)
        path.chmod(0o666)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.deadline = 0
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)

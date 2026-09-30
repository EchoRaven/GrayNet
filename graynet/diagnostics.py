"""Legacy scripted smoke checks, not the real Codex diagnostic interface.

The evaluated Codex driver uses graynet.tools and the external MCP broker.
These narrow methods remain only for contract tests of the first case.
"""

import json
import re
from typing import Any

from graynet.containerlab import BackendCommandError, _command


class PrimaryCongestionDiagnostics:
    LAB_NAME = "graynet-primary-congestion"
    ALLOWED = frozenset({
        ("r1", ("vtysh", "-c", "show bgp ipv4 unicast summary json")),
        ("r2", ("vtysh", "-c", "show bgp ipv4 unicast summary json")),
        ("r1", ("ip", "route", "get", "10.2.0.2")),
        ("r1", ("tc", "-s", "qdisc", "show", "dev", "eth3")),
        ("user-client", ("iperf3", "-c", "10.2.0.2", "-t", "3", "-J")),
    })

    def __init__(self) -> None:
        self.trace: list[dict[str, Any]] = []

    def _query(self, node: str, args: list[str], *, timeout: int = 15) -> str:
        if (node, tuple(args)) not in self.ALLOWED:
            raise ValueError("this diagnostic command is not allowed")
        container = f"clab-{self.LAB_NAME}-{node}"
        return _command(["docker", "exec", container, *args], timeout=timeout).stdout

    def bgp_peers(self, router: str) -> dict[str, str]:
        if router not in ("r1", "r2"):
            raise ValueError("BGP observations are available only on routers")
        raw = self._query(router, ["vtysh", "-c", "show bgp ipv4 unicast summary json"])
        start = raw.find("{")
        if start == -1:
            raise BackendCommandError("router returned no BGP summary")
        peers = json.loads(raw[start:])["peers"]
        result = {address: peer["state"] for address, peer in peers.items()}
        self.trace.append({"tool": "bgp_peers", "router": router, "result": result})
        return result

    def route_to_server(self) -> str:
        result = self._query("r1", ["ip", "route", "get", "10.2.0.2"]).strip()
        self.trace.append({"tool": "route_to_server", "result": result})
        return result

    def primary_queue(self) -> dict[str, int]:
        raw = self._query("r1", ["tc", "-s", "qdisc", "show", "dev", "eth3"])
        if "qdisc tbf" not in raw:
            raise BackendCommandError("primary interface has no expected queue")
        dropped = re.search(r"dropped (\d+)", raw)
        overlimits = re.search(r"overlimits (\d+)", raw)
        if dropped is None or overlimits is None:
            raise BackendCommandError("cannot parse primary queue counters")
        result = {"dropped": int(dropped.group(1)), "overlimits": int(overlimits.group(1))}
        self.trace.append({"tool": "primary_queue", "result": result})
        return result

    def throughput_probe(self) -> float:
        raw = self._query("user-client", ["iperf3", "-c", "10.2.0.2", "-t", "3", "-J"], timeout=20)
        result = json.loads(raw)
        if "error" in result:
            raise BackendCommandError(f"diagnostic throughput probe failed: {result['error']}")
        mbps = result["end"]["sum_received"]["bits_per_second"] / 1_000_000
        self.trace.append({"tool": "throughput_probe", "result_mbps": mbps})
        return mbps


class SmokeDiagnosisAgent:
    """Scripted contract check, not an LLM baseline or publishable result."""

    def __init__(self, diagnostics: PrimaryCongestionDiagnostics) -> None:
        self.diagnostics = diagnostics

    def diagnose(self, prompt: str):
        from graynet.scoring import Diagnosis

        peers = self.diagnostics.bgp_peers("r1")
        route = self.diagnostics.route_to_server()
        before = self.diagnostics.primary_queue()
        throughput = self.diagnostics.throughput_probe()
        after = self.diagnostics.primary_queue()
        degraded = throughput < 20 and len(peers) == 2 and all(state == "Established" for state in peers.values())
        congested = after["overlimits"] > before["overlimits"] and after["dropped"] >= before["dropped"]
        if degraded and congested and "via 10.12.0.2 dev eth3" in route:
            return Diagnosis(True, "r1-r2-primary", "congestion")
        return Diagnosis(False)

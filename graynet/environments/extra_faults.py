"""Private fault primitives beyond queue impairments. Never expose these controls to agents.

Each primitive changes one bounded piece of state on one managed device and
restores it on stop. Routing primitives (link down, BGP detour, link flapping)
declare ``changes_routing`` so the backend tolerates route and BGP-session
changes while they are active, and waits for normal routing after recovery.
"""

import ipaddress
import json
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from graynet.environments.containerlab import ContainerlabBackend

TCP_BUFFER_KEYS = {"receive": "net.ipv4.tcp_rmem", "send": "net.ipv4.tcp_wmem"}
ROUTE_MAP = "POLICY-IN"


class ExtraFault:
    """Shared plumbing: one node, optional interface, start/verify/stop."""

    changes_routing = False
    fields: frozenset[str] = frozenset()
    needs_interface = True

    def __init__(self, backend: "ContainerlabBackend", spec: dict[str, Any]) -> None:
        self.backend = backend
        self.spec = spec
        self.kind = spec["kind"]
        self.rate = 0.0
        self.active = self.started = False
        if (
            set(spec)
            - {"kind", "node", "duration_seconds", *self.fields}
            - ({"interface"} if self.needs_interface else set())
        ):
            raise ValueError("unsupported fault primitive or unexpected injector fields")
        self.node = spec.get("node")
        interfaces = backend.network.policy.interfaces
        if self.node not in interfaces:
            raise ValueError(f"{self.kind} needs a managed node")
        if self.needs_interface:
            self.interface = spec.get("interface")
            if self.interface not in interfaces[self.node]:
                raise ValueError(f"{self.kind} needs an existing managed data-plane interface")
            if (self.node, self.interface) == (backend.queue_node, backend.queue_interface):
                raise ValueError("do not replace the operational shaper with a fault injector")

    def _integer(self, name: str, low: int, high: int) -> int:
        value = self.spec.get(name)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be an integer from {low} to {high}")
        return value

    def _link(self) -> dict[str, Any]:
        raw = self.backend._docker(
            self.node, "ip", "-j", "-s", "link", "show", "dev", self.interface
        )
        return json.loads(raw)[0]

    def snapshot(self) -> dict[str, Any]:
        result: dict[str, Any] = {"kind": self.kind, "active": self.active}
        if self.needs_interface:
            link = self._link()
            result.update(mtu=link.get("mtu"), flags=link.get("flags"), stats=link.get("stats64"))
        return result

    def start(self) -> None:
        self.verify("baseline")
        self.started = True
        self._apply()
        self.active = True
        time.sleep(1)
        self.verify("incident")

    def stop(self) -> None:
        if not self.started:
            return
        self._restore()
        self.active = self.started = False
        if self.changes_routing:
            self.backend._wait_for_routing()
        time.sleep(1)
        self.verify("recovery")

    def _apply(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def _restore(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def verify(self, phase: str) -> None:  # pragma: no cover - overridden
        raise NotImplementedError


class MtuMismatch(ExtraFault):
    """One interface receives with a smaller MTU than its peer sends: large frames vanish."""

    fields = frozenset({"mtu"})

    def __init__(self, backend, spec):
        super().__init__(backend, spec)
        self.mtu = self._integer("mtu", 576, backend.network.mtu - 1)

    def _apply(self):
        self.backend._docker(
            self.node, "ip", "link", "set", "dev", self.interface, "mtu", str(self.mtu)
        )

    def _restore(self):
        self.backend._docker(
            self.node,
            "ip",
            "link",
            "set",
            "dev",
            self.interface,
            "mtu",
            str(self.backend.network.mtu),
        )

    def verify(self, phase):
        expected = self.mtu if phase == "incident" else self.backend.network.mtu
        if self._link().get("mtu") != expected:
            raise RuntimeError(f"interface MTU state changed during {phase}")


class TcpBuffer(ExtraFault):
    """A host's TCP receive or send buffer limit is set too small."""

    fields = frozenset({"direction", "max_bytes"})
    needs_interface = False

    def __init__(self, backend, spec):
        super().__init__(backend, spec)
        if self.node not in (backend.client, backend.server):
            raise ValueError("TCP buffer faults apply to the service client or server")
        self.key = TCP_BUFFER_KEYS.get(spec.get("direction"))
        if self.key is None:
            raise ValueError("direction must be receive or send")
        self.max_bytes = self._integer("max_bytes", 4096, 1_000_000)
        self.original: str | None = None

    def _read(self) -> list[int]:
        return [
            int(part) for part in self.backend._docker(self.node, "sysctl", "-n", self.key).split()
        ]

    def _apply(self):
        self.original = " ".join(str(part) for part in self._read())
        default = min(16384, self.max_bytes)
        self.backend._docker(
            self.node, "sysctl", "-w", f"{self.key}=4096 {default} {self.max_bytes}"
        )

    def _restore(self):
        if self.original:
            self.backend._docker(self.node, "sysctl", "-w", f"{self.key}={self.original}")

    def verify(self, phase):
        limited = self._read()[-1] == self.max_bytes
        if limited != (phase == "incident"):
            raise RuntimeError(f"TCP buffer state changed during {phase}")


class LinkDown(ExtraFault):
    """An interface is administratively down; routing fails over to a backup path."""

    changes_routing = True

    def _apply(self):
        self.backend._docker(self.node, "ip", "link", "set", "dev", self.interface, "down")

    def _restore(self):
        self.backend._docker(self.node, "ip", "link", "set", "dev", self.interface, "up")

    def verify(self, phase):
        up = "UP" in (self._link().get("flags") or [])
        if up == (phase == "incident"):
            raise RuntimeError(f"interface administrative state changed during {phase}")


def _peer_address(backend: "ContainerlabBackend", node: str, interface: str) -> str:
    rows = json.loads(backend._docker(node, "ip", "-j", "addr", "show", "dev", interface))
    for info in rows[0].get("addr_info", []):
        if info.get("family") == "inet":
            network = ipaddress.ip_interface(f"{info['local']}/{info['prefixlen']}").network
            hosts = [str(host) for host in network.hosts() if str(host) != info["local"]]
            if len(hosts) == 1:
                return hosts[0]
    raise RuntimeError(f"{node}:{interface} has no point-to-point BGP neighbor")


class BgpDetour(ExtraFault):
    """An inbound policy prepends the neighbor's AS, so the router prefers a worse path."""

    changes_routing = True
    fields = frozenset({"prepend"})

    def __init__(self, backend, spec):
        super().__init__(backend, spec)
        if self.node not in backend.network.policy.routers:
            raise ValueError("a BGP detour needs a managed router")
        self.prepend = self._integer("prepend", 1, 10)
        self.peer: str | None = None
        self.asn: int | None = None

    def _vtysh(self, *commands: str) -> str:
        argv = [part for command in commands for part in ("-c", command)]
        return self.backend._docker(self.node, "vtysh", *argv)

    def _service_route(self) -> str:
        return self.backend._docker(
            self.node, "ip", "route", "get", self.backend.USER_SERVER_IP
        ).strip()

    def _apply(self):
        self.peer = _peer_address(self.backend, self.node, self.interface)
        raw = self._vtysh("show bgp ipv4 unicast summary json")
        self.asn = int(json.loads(raw[raw.find("{") :])["as"])
        self._vtysh(
            "configure terminal",
            f"route-map {ROUTE_MAP} permit 10",
            f"set as-path prepend last-as {self.prepend}",
            "exit",
            f"router bgp {self.asn}",
            "address-family ipv4 unicast",
            f"neighbor {self.peer} route-map {ROUTE_MAP} in",
            "end",
            f"clear bgp ipv4 unicast {self.peer} soft in",
        )
        # The detour must actually move the service route off this interface.
        for _ in range(30):
            if f"dev {self.interface}" not in self._service_route():
                return
            time.sleep(1)
        raise RuntimeError("the BGP policy did not move the service route")

    def _restore(self):
        if self.peer is None or self.asn is None:
            return
        self._vtysh(
            "configure terminal",
            f"router bgp {self.asn}",
            "address-family ipv4 unicast",
            f"no neighbor {self.peer} route-map {ROUTE_MAP} in",
            "exit-address-family",
            "exit",
            f"no route-map {ROUTE_MAP}",
            "end",
            f"clear bgp ipv4 unicast {self.peer} soft in",
        )

    def verify(self, phase):
        config = self._vtysh("show running-config")
        applied = f"route-map {ROUTE_MAP} in" in config
        if applied != (phase == "incident"):
            raise RuntimeError(f"BGP policy state changed during {phase}")


class LinkFlap(ExtraFault):
    """An interface repeatedly goes down and comes back up."""

    changes_routing = True
    fields = frozenset({"down_seconds", "up_seconds"})

    def __init__(self, backend, spec):
        super().__init__(backend, spec)
        self.down_seconds = self._integer("down_seconds", 2, 120)
        self.up_seconds = self._integer("up_seconds", 2, 120)
        self.events: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: str | None = None

    def _set(self, state: str) -> None:
        self.backend._docker(self.node, "ip", "link", "set", "dev", self.interface, state)
        self.events.append({"state": state, "monotonic": time.monotonic()})

    def _apply(self):
        self._stop.clear()
        self._error = None
        self._set("down")

        def run():
            try:
                while True:
                    if self._stop.wait(self.down_seconds):
                        return
                    self._set("up")
                    if self._stop.wait(self.up_seconds):
                        return
                    self._set("down")
            except Exception as exc:
                self._error = f"{type(exc).__name__}: {exc}"

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def _restore(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
            if self._thread.is_alive():
                raise RuntimeError("link flap scheduler did not stop")
        self._set("up")
        self.backend.evidence["flap_events"] = self.events

    def verify(self, phase):
        if self._error:
            raise RuntimeError("link flap scheduler failed: " + self._error)
        running = self._thread is not None and self._thread.is_alive()
        if running != (phase == "incident"):
            raise RuntimeError(f"link flap state changed during {phase}")
        if phase != "incident" and "UP" not in (self._link().get("flags") or []):
            raise RuntimeError(f"interface is not up during {phase}")


EXTRA_FAULTS: dict[str, type[ExtraFault]] = {
    "link_mtu_mismatch": MtuMismatch,
    "tcp_buffer": TcpBuffer,
    "link_down": LinkDown,
    "bgp_detour": BgpDetour,
    "link_flap": LinkFlap,
}

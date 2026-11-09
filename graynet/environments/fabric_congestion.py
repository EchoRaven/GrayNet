"""Cross traffic and egress queue measurements for the shared uplink case."""

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from graynet.runtime.commands import CommandError

if TYPE_CHECKING:
    from graynet.environments.fabric import FabricBackend

UDP_PORT = 5201
LINK_RATE = "45mbit"
LOAD_RATE = "54M"
QUEUE_LIMIT = "160kb"
LOAD_SECONDS = 90


@dataclass(frozen=True)
class Congestion:
    """One egress shared by HTTP responses and a separate UDP flow."""

    node: str
    interface: str
    sender: str
    receiver: str

    @classmethod
    def from_case(cls, backend: "FabricBackend") -> "Congestion":
        """Resolve the uplink and traffic endpoints against the topology."""
        fault = backend.case.fault
        if set(fault) != {"kind", "node", "interface", "sender", "receiver"}:
            raise ValueError("congestion requires one uplink and two cross traffic endpoints")
        target = cls(fault["node"], fault["interface"], fault["sender"], fault["receiver"])
        sender = backend.hosts.get(target.sender)
        receiver = backend.hosts.get(target.receiver)
        if (
            not sender
            or sender.role != "aux"
            or sender.rack != target.node
            or not receiver
            or receiver.role != "client"
            or not any(
                f"{target.node}:{target.interface}" in link
                and any(item.split(":")[0] in backend.spines for item in link)
                for link in backend.links
            )
        ):
            raise ValueError("cross traffic must travel from a service rack over a spine uplink")
        return target

    def start(self, backend: "FabricBackend") -> dict:
        """Start an independent UDP stream verified to select the target egress."""
        source = backend.hosts[self.sender]
        destination = backend.hosts[self.receiver]
        ingress = next(
            item.split(":")[1]
            for link in backend.links
            if f"{self.sender}:eth1" in link
            for item in link
            if item.startswith(f"{self.node}:")
        )
        for port in range(16000, 16032):
            raw = backend._ns(
                self.node,
                "ip",
                "-j",
                "route",
                "get",
                destination.address,
                "from",
                source.address,
                "iif",
                ingress,
                "ipproto",
                "udp",
                "sport",
                str(port),
                "dport",
                str(UDP_PORT),
            )
            route = json.loads(raw)[0]
            if route.get("dev") == self.interface:
                break
        else:
            raise CommandError("no cross traffic flow selected the target uplink")

        backend._docker(
            self.receiver,
            "iperf3",
            "-s",
            "-1",
            "-B",
            destination.address,
            "-p",
            str(UDP_PORT),
            detached=True,
        )
        backend._ns(
            self.node,
            "tc",
            "qdisc",
            "add",
            "dev",
            self.interface,
            "root",
            "tbf",
            "rate",
            LINK_RATE,
            "burst",
            "24kb",
            "limit",
            QUEUE_LIMIT,
        )
        backend.active = True
        time.sleep(0.2)
        backend._docker(
            self.sender,
            "iperf3",
            "-c",
            destination.address,
            "-B",
            source.address,
            "-u",
            "-b",
            LOAD_RATE,
            "-l",
            "1200",
            "--cport",
            str(port),
            "-p",
            str(UDP_PORT),
            "-t",
            str(LOAD_SECONDS),
            detached=True,
        )
        time.sleep(0.4)
        if not self.running(backend):
            raise CommandError("UDP cross traffic did not start")
        packets = backend._ns(
            self.node,
            "tcpdump",
            "-p",
            "-ni",
            self.interface,
            "-Q",
            "out",
            "-c",
            "8",
            "udp",
            "and",
            "src",
            "host",
            source.address,
            "and",
            "src",
            "port",
            str(port),
            "and",
            "dst",
            "host",
            destination.address,
            "and",
            "dst",
            "port",
            str(UDP_PORT),
        ).splitlines()
        if len(packets) != 8:
            raise CommandError("cross traffic was not observed leaving the target uplink")
        return {
            "route": route,
            "sender": self.sender,
            "receiver": self.receiver,
            "source_port": port,
            "destination_port": UDP_PORT,
            "offered_rate": LOAD_RATE,
            "link_rate": LINK_RATE,
            "packets_observed_on_egress": packets,
        }

    def running(self, backend: "FabricBackend") -> bool:
        """Check whether the owned cross traffic process still runs."""
        return backend._docker(self.sender, "sh", "-c", "pidof iperf3 || true").strip() != ""

    def stop(self, backend: "FabricBackend") -> None:
        """Stop the added workload and remove the owned root queue."""
        backend._ns(self.node, "tc", "qdisc", "del", "dev", self.interface, "root")
        # Each participant belongs to this run. The workload may have exited on its own.
        for node in (self.sender, self.receiver):
            backend._docker(
                node, "sh", "-c", 'pids=$(pidof iperf3); if [ -n "$pids" ]; then kill $pids; fi'
            )


def queue_counters(raw: str, interfaces: tuple[str, ...]) -> dict[str, dict[str, int]]:
    """Project root queue counters onto managed interface names."""
    return {
        queue["dev"]: {
            key: queue.get(key, 0)
            for key in ("bytes", "packets", "drops", "overlimits", "backlog", "qlen")
        }
        for queue in json.loads(raw)
        if queue.get("root") and queue.get("dev") in interfaces
    }

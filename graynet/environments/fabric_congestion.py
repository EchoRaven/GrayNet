"""Cross traffic and egress queue measurements for the shared uplink case."""

import json
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from graynet.environments.fabric_capture import capture_packets
from graynet.runtime.commands import CommandError

if TYPE_CHECKING:
    from graynet.environments.fabric import FabricBackend

UDP_PORT = 5201
SOURCE_PORTS = range(16000, 16016)
LINK_RATE = "45mbit"
LOAD_RATE = "54M"
QUEUE_LIMIT = "160kb"
LOAD_SECONDS = 90
MIN_EGRESS_PACKETS = 8


def udp_egress_packets(
    lines: list[str], source: str, destination: str, port: int
) -> dict[str, list[str]]:
    """Group packets from the exact UDP data stream by observed egress."""
    pattern = re.compile(
        rf"^\d+\.\d+\s+(eth\d+)\s+Out\s+IP\s+"
        rf"{re.escape(source)}\.{port} > {re.escape(destination)}\.{UDP_PORT}: UDP"
    )
    observed: dict[str, list[str]] = {}
    for line in lines:
        if match := pattern.match(line):
            observed.setdefault(match[1], []).append(line)
    return observed


@dataclass
class Congestion:
    """One egress shared by HTTP responses and a separate UDP flow."""

    node: str
    interface: str
    sender: str
    receiver: str
    queue_installed: bool = field(default=False, init=False)
    duration_seconds: int = field(default=LOAD_SECONDS, init=False)

    @classmethod
    def from_case(cls, backend: "FabricBackend") -> "Congestion":
        """Resolve the uplink and traffic endpoints against the topology."""
        fault = backend.case.fault
        fields = {"node", "interface", "sender", "receiver"}
        if set(fault) != {"kind", *fields} or any(
            not isinstance(fault[key], str) for key in fields
        ):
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

    def _start_stream(
        self, backend: "FabricBackend", source: str, destination: str, port: int
    ) -> None:
        backend._docker(
            self.receiver,
            "iperf3",
            "-s",
            "-1",
            "-B",
            destination,
            "-p",
            str(UDP_PORT),
            detached=True,
        )
        time.sleep(0.15)
        backend._docker(
            self.sender,
            "iperf3",
            "-c",
            destination,
            "-B",
            source,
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
            str(self.duration_seconds),
            detached=True,
        )

    def start(self, backend: "FabricBackend") -> None:
        """Select and keep a running stream observed on the shared egress."""
        source = backend.hosts[self.sender].address
        destination = backend.hosts[self.receiver].address
        namespace = {self.node: backend.namespaces[self.node]}
        expression = (
            f"ip and udp and src host {source} and dst host {destination} and dst port {UDP_PORT}"
        )
        attempts = []
        evidence = backend.evidence["cross_traffic"] = {
            "attempts": attempts,
            "sender": self.sender,
            "receiver": self.receiver,
            "destination_port": UDP_PORT,
            "offered_rate": LOAD_RATE,
            "link_rate": LINK_RATE,
        }
        backend.active = True
        for port in SOURCE_PORTS:
            with capture_packets(namespace, expression) as capture:
                self._start_stream(backend, source, destination, port)
                time.sleep(0.35)
            egresses = udp_egress_packets(capture[self.node], source, destination, port)
            counts = {interface: len(rows) for interface, rows in egresses.items()}
            attempts.append({"source_port": port, "observed_packets_by_egress": counts})
            if counts.get(self.interface, 0) >= MIN_EGRESS_PACKETS and self.running(backend):
                break
            self._stop_stream(backend)
        else:
            raise CommandError("no running cross traffic stream selected the target uplink")
        evidence["source_port"] = port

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
        self.queue_installed = True
        with capture_packets(namespace, expression) as capture:
            time.sleep(0.2)
        packets = udp_egress_packets(capture[self.node], source, destination, port).get(
            self.interface, []
        )
        evidence["packets_observed_on_egress"] = packets[:MIN_EGRESS_PACKETS]
        if len(packets) < MIN_EGRESS_PACKETS:
            raise CommandError("cross traffic was not observed on the shaped uplink")

    def running(self, backend: "FabricBackend") -> bool:
        """Check whether the owned cross traffic process still runs."""
        return bool(backend._docker(self.sender, "sh", "-c", "pidof iperf3 || true").strip())

    def _stop_stream(self, backend: "FabricBackend") -> None:
        for node in (self.sender, self.receiver):
            backend._docker(
                node, "sh", "-c", 'pids=$(pidof iperf3); if [ -n "$pids" ]; then kill $pids; fi'
            )

    def stop(self, backend: "FabricBackend") -> None:
        """Stop the owned stream and remove its queue."""
        self._stop_stream(backend)
        if self.queue_installed:
            backend._ns(self.node, "tc", "qdisc", "del", "dev", self.interface, "root")
            self.queue_installed = False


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

"""Run Unbound servers and collect DNS observations on the lab data plane."""

import re
import time
from collections.abc import Callable

from graynet.runtime.commands import CommandError, run_process

IMAGE = "graynet-fabric-cache:0.1"
CONFIG = "/tmp/graynet-unbound.conf"
RCODE = re.compile(r"status: ([A-Z]+),")
QUERY_TIME = re.compile(r";; Query time: (\d+) msec")
FLAGS = re.compile(r"^;; flags: ([^;]+);", re.MULTILINE)
PACKET = re.compile(
    r"^(\d+\.\d+) eth\d+\s+(?:In|Out)\s+IP "
    r"([\d.]+)\.(\d+) > ([\d.]+)\.(\d+): (\d+)(.*)$"
)
QUESTION = re.compile(r"\bA\? ([a-z0-9.-]+) ")


def upstream_exchanges(captures: dict[str, list[str]]) -> list[dict]:
    """Join queries to replies by DNS ID and the UDP address and port pair."""
    queries = {}
    replies = {}
    for lines in captures.values():
        for line in lines:
            if not (packet := PACKET.match(line)):
                continue
            stamp, source, sport, target, dport, query_id, data = packet.groups()
            if dport == "53" and (question := QUESTION.search(data)):
                key = source, sport, target, query_id
                queries.setdefault(
                    key,
                    {
                        "time": float(stamp),
                        "resolver": source,
                        "authority": target,
                        "name": question[1],
                        "query_id": int(query_id),
                    },
                )
            elif sport == "53":
                key = target, dport, source, query_id
                if "NXDomain" in data:
                    replies[key] = "NXDOMAIN"
                elif "ServFail" in data or "Refused" in data:
                    replies[key] = "SERVFAIL" if "ServFail" in data else "REFUSED"
                elif re.match(r"^[+*|$%-]*\s+\d+/\d+/\d+\b", data):
                    replies[key] = "NOERROR"
    return [
        {**row, "rcode": replies.get(key)}
        for key, row in sorted(queries.items(), key=lambda item: item[1]["time"])
    ]


class ResolverLab:
    """Own helper containers in network namespaces already managed by Containerlab."""

    def __init__(
        self,
        namespace: Callable[[str], str],
        addresses: dict[str, str],
        *,
        image: str = IMAGE,
        dnssec: bool = False,
    ) -> None:
        self.namespace = namespace
        self.addresses = addresses
        self.image = image
        self.dnssec = dnssec
        self.containers: dict[str, str] = {}

    def _spawn(self, node: str, options: list[str], command: list[str]) -> None:
        network = self.namespace(node)
        self.containers[node] = run_process(
            [
                "docker",
                "run",
                "-d",
                "--name",
                f"{network}-dns-helper",
                "--network",
                f"container:{network}",
                *options,
                self.image,
                *command,
            ],
            timeout=20,
        ).stdout.strip()

    def start_client(self, node: str) -> None:
        """Start a query client on an existing frontend."""
        self._spawn(node, [], ["sleep", "infinity"])

    def start_server(self, node: str, zones: str, *, validate: bool = False) -> None:
        """Bind Unbound to the managed data-plane address and enable its local socket."""
        address = self.addresses[node]
        config = f"""
server:
    interface: {address}
    outgoing-interface: {address}
    access-control: 10.83.0.0/16 allow
    do-ip6: no
    username: ""
    chroot: ""
    directory: "/tmp"
    pidfile: "/tmp/graynet-unbound.pid"
    module-config: "{"validator iterator" if validate else "iterator"}"
    use-syslog: no
    cache-max-negative-ttl: 900
remote-control:
    control-enable: yes
    control-interface: "/tmp/graynet-unbound.sock"
{zones}
"""
        self._spawn(
            node,
            ["-e", f"GRAYNET_UNBOUND_CONFIG={config}"],
            [
                "sh",
                "-ec",
                f'printf "%s" "$GRAYNET_UNBOUND_CONFIG" > {CONFIG}; exec unbound -d -c {CONFIG}',
            ],
        )
        deadline = time.monotonic() + 8
        last_error = None
        while time.monotonic() < deadline:
            try:
                if "is running" in self.control(node, "status"):
                    return
            except CommandError as exc:
                last_error = exc
            time.sleep(0.2)
        raise CommandError(f"Unbound did not start on {node}") from last_error

    def control(self, node: str, *arguments: str) -> str:
        """Apply an evaluator-only operation to an owned Unbound process."""
        return run_process(
            ["docker", "exec", self.containers[node], "unbound-control", "-c", CONFIG, *arguments],
            timeout=5,
        ).stdout

    def execute(self, node: str, *arguments: str, detached: bool = False) -> str:
        """Run an evaluator command inside an owned helper."""
        options = ["-d"] if detached else []
        return run_process(
            ["docker", "exec", *options, self.containers[node], *arguments], timeout=20
        ).stdout

    def lookup(self, source: str, target: str, name: str) -> dict:
        """Query one lab DNS server and record the actual response."""
        result = run_process(
            [
                "docker",
                "exec",
                self.containers[source],
                "dig",
                f"@{self.addresses[target]}",
                name,
                "A",
                "+tries=1",
                "+time=1",
                "+noall",
                "+comments",
                "+answer",
                "+authority",
                "+stats",
                *(("+dnssec",) if self.dnssec else ()),
            ],
            timeout=5,
            check=False,
        )
        raw = result.stdout
        header = RCODE.search(raw)
        if not header:
            if result.returncode != 9:
                raise CommandError(f"invalid DNS query output from {source} to {target}")
            return {
                "time": time.time(),
                "client": source,
                "server": target,
                "name": name,
                "rcode": "TIMEOUT",
                "answers": [],
                "soa_ttl": None,
                "latency_ms": None,
            }
        records = [
            line.split() for line in raw.splitlines() if line.strip() and not line.startswith(";")
        ]
        latency = QUERY_TIME.search(raw)
        proof = {}
        if self.dnssec:
            flags = FLAGS.search(raw)
            proof = {
                "authenticated": bool(flags and "ad" in flags[1].split()),
                "nsec": [
                    {"owner": row[0], "next": row[4], "ttl": int(row[1])}
                    for row in records
                    if row[3] == "NSEC"
                ],
            }
        return {
            "time": time.time(),
            "client": source,
            "server": target,
            "name": name,
            "rcode": header[1],
            "answers": [row[-1] for row in records if row[3] == "A"],
            "soa_ttl": next((int(row[1]) for row in records if row[3] == "SOA"), None),
            "latency_ms": int(latency[1]) if latency else None,
            **proof,
        }

    def remove(self, node: str) -> str:
        """Remove one helper after collecting its bounded diagnostic log."""
        container = self.containers[node]
        log = run_process(["docker", "logs", "--tail", "60", container], check=False)
        run_process(["docker", "rm", "-f", container])
        del self.containers[node]
        return (log.stdout + log.stderr).strip()

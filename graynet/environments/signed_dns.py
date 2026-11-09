"""Prepare and publish signed zone snapshots inside an owned authority."""

from graynet.environments.dns_resolver import ResolverLab

IMAGE = "graynet-fabric-dnssec:0.1"
ZONE = "secure.graynet.test."
ZONE_ROOT = "/tmp/graynet-signed"
PROOF_TTL = 600
ANSWER_TTL = 3
RANGES = {
    "interior": ("delta", "echo", "tango"),
    "wrap": ("victor", "zulu", "bravo"),
}


def covering_intervals(records: list[dict], name: str) -> set[tuple[str, str]]:
    """Find signed name intervals that cover a name in canonical DNS order."""
    target = tuple(reversed(name.rstrip(".").lower().split(".")))
    intervals = set()
    for record in records:
        owner, successor = record["owner"], record["next"]
        start = tuple(reversed(owner.rstrip(".").lower().split(".")))
        end = tuple(reversed(successor.rstrip(".").lower().split(".")))
        inside = start < target < end if start < end else target > start or target < end
        if inside:
            intervals.add((owner, successor))
    return intervals


class SignedAuthority:
    """Serve three serials of one DNSSEC zone from a BIND helper."""

    def __init__(self, lab: ResolverLab, node: str, answers: dict[str, str]) -> None:
        self.lab = lab
        self.node = node
        self.answers = answers
        self.anchor = ""

    def _exec(self, *arguments: str, detached: bool = False) -> str:
        return self.lab.execute(self.node, *arguments, detached=detached)

    def _write(self, file: str, content: str) -> None:
        self._exec("sh", "-ec", 'printf "%s" "$1" > "$2"', "write", content, file)

    def _zone(self, serial: int, *, present: bool) -> str:
        lines = [
            f"$ORIGIN {ZONE}",
            f"$TTL {PROOF_TTL}",
            f"@ IN SOA ns.{ZONE} hostmaster.{ZONE} {serial} 600 60 86400 {PROOF_TTL}",
            f"@ IN NS ns.{ZONE}",
            f"ns IN A {self.lab.addresses[self.node]}",
            "alfa IN A 10.83.14.2",
            "sierra IN A 10.83.24.2",
        ]
        if present:
            lines.extend(
                f"{name} {ANSWER_TTL} IN A {address}" for name, address in self.answers.items()
            )
        return "\n".join(lines) + "\n"

    def start(self) -> None:
        """Create disposable keys and start the authority with the healthy zone."""
        self.lab.start_client(self.node)
        self._exec("mkdir", "-p", ZONE_ROOT)
        key = self._exec(
            "dnssec-keygen", "-q", "-K", ZONE_ROOT, "-a", "ECDSAP256SHA256", "-f", "KSK", ZONE
        ).strip()
        self._exec("dnssec-keygen", "-q", "-K", ZONE_ROOT, "-a", "ECDSAP256SHA256", ZONE)
        self.anchor = next(
            line
            for line in self._exec("cat", f"{ZONE_ROOT}/{key}.key").splitlines()
            if line and not line.startswith(";")
        )
        for serial in (1, 2, 3):
            zone = f"{ZONE_ROOT}/{serial}.zone"
            self._write(zone, self._zone(serial, present=serial != 2))
            self._exec(
                "dnssec-signzone",
                "-q",
                "-S",
                "-K",
                ZONE_ROOT,
                "-d",
                ZONE_ROOT,
                "-o",
                ZONE,
                "-f",
                f"{zone}.signed",
                zone,
            )
        self._exec("cp", f"{ZONE_ROOT}/1.zone.signed", f"{ZONE_ROOT}/live.signed")
        config = f"""
options {{
    directory "{ZONE_ROOT}";
    listen-on port 53 {{ {self.lab.addresses[self.node]}; }};
    listen-on-v6 {{ none; }};
    recursion no;
    allow-query {{ 10.83.0.0/16; }};
    dnssec-validation no;
    pid-file "{ZONE_ROOT}/named.pid";
}};
zone "{ZONE}" IN {{ type primary; file "live.signed"; }};
"""
        self._write(f"{ZONE_ROOT}/named.conf", config)
        self._exec(
            "sh",
            "-ec",
            f"exec named -g -n 2 -c {ZONE_ROOT}/named.conf > {ZONE_ROOT}/named.log 2>&1",
            detached=True,
        )

    def publish(self, serial: int) -> None:
        """Load a prepared zone version without interrupting the authority."""
        self._exec(
            "sh",
            "-ec",
            f'cp {ZONE_ROOT}/"$1".zone.signed {ZONE_ROOT}/live.signed; kill -HUP "$(cat {ZONE_ROOT}/named.pid)"',
            "publish",
            str(serial),
        )

"""Run disposable PostgreSQL nodes in existing lab network namespaces."""

import json
import re
import time
from collections.abc import Callable
from typing import TypeVar

from graynet.runtime.commands import CommandError, run_process

IMAGE = "postgres@sha256:665dc7b37ac52a17e298511414c21d23ffa4e6a6ef6225b3e5d59c7afb35e994"
LAB_PASSWORD = "graynet-disposable-lab"
WAL_KEEP = "wal_keep_size=128MB"
FOLLOW = """
set -eu
chown postgres:postgres "$PGDATA"
chmod 0700 "$PGDATA"
gosu postgres pg_basebackup -h "$LEADER" -U postgres -D "$PGDATA" -R -X stream -c fast -w
exec gosu postgres postgres -c "listen_addresses=$BIND_ADDRESS" -c wal_log_hints=on -c "$WAL_KEEP"
"""
TIMING = re.compile(r"Time: ([\d.]+) ms(?: \(.*\))?")
T = TypeVar("T")


def wait_for(check: Callable[[], T], description: str, *, timeout: int = 45) -> T:
    """Wait for an observed service state, reporting the last command failure."""
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            if result := check():
                return result
        except CommandError as exc:
            last_error = exc
        time.sleep(0.2)
    raise CommandError(description) from last_error


class ReplicaCluster:
    """Own database and client containers attached to managed lab hosts."""

    def __init__(self, namespace: Callable[[str], str], addresses: dict[str, str]) -> None:
        self.namespace = namespace
        self.addresses = addresses
        self.containers: dict[str, str] = {}

    def _start(self, node: str, options: list[str], command: list[str]) -> None:
        name = f"{self.namespace(node)}-pg"
        self.containers[node] = run_process(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--network",
                f"container:{self.namespace(node)}",
                "-e",
                f"PGPASSWORD={LAB_PASSWORD}",
                *options,
                IMAGE,
                *command,
            ],
            timeout=25,
        ).stdout.strip()

    def start_client(self, node: str) -> None:
        """Start a SQL client in the network namespace of a frontend."""
        self._start(node, ["--entrypoint", "sleep"], ["infinity"])

    def start_database(self, node: str, *, leader: str | None = None) -> None:
        """Initialize a primary or clone a streaming replica from a live leader."""
        address = self.addresses[node]
        if leader is None:
            self._start(
                node,
                ["-e", f"POSTGRES_PASSWORD={LAB_PASSWORD}"],
                [
                    "postgres",
                    "-c",
                    f"listen_addresses={address}",
                    "-c",
                    "wal_log_hints=on",
                    "-c",
                    WAL_KEEP,
                ],
            )
        else:
            self._start(
                node,
                [
                    "-e",
                    f"LEADER={self.addresses[leader]}",
                    "-e",
                    f"BIND_ADDRESS={address}",
                    "-e",
                    f"WAL_KEEP={WAL_KEEP}",
                    "--entrypoint",
                    "bash",
                ],
                ["-ec", FOLLOW],
            )
        wait_for(
            lambda: self.sql(node, node, "SELECT 1") == "1",
            f"PostgreSQL did not open at {node}",
        )
        if leader is not None:
            return
        for peer in self.addresses.values():
            run_process(
                [
                    "docker",
                    "exec",
                    self.containers[node],
                    "sh",
                    "-ec",
                    'printf "\\nhost replication postgres %s/32 scram-sha-256\\n" "$1" >> "$PGDATA/pg_hba.conf"',
                    "allow-replication",
                    peer,
                ]
            )
        self.sql(node, node, "SELECT pg_reload_conf()")

    def _psql(self, source: str, target: str, *statements: str) -> str:
        args = [value for statement in statements for value in ("-c", statement)]
        return run_process(
            [
                "docker",
                "exec",
                "-e",
                "PGCONNECT_TIMEOUT=2",
                self.containers[source],
                "psql",
                "-h",
                self.addresses[target],
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-w",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                *args,
            ],
            timeout=12,
        ).stdout.strip()

    def sql(self, source: str, target: str, statement: str) -> str:
        """Execute one SQL statement on a managed database."""
        return self._psql(source, target, statement)

    def workload(
        self, source: str, target: str, statement: str, count: int
    ) -> list[tuple[str, float]]:
        """Measure statements on one connection with psql's client timer."""
        lines = [
            line
            for line in self._psql(
                source, target, r"\timing on", *([statement] * count)
            ).splitlines()
            if not line.startswith("INSERT ")
        ]
        if not lines or lines[0] != "Timing is on." or len(lines) != count * 2 + 1:
            raise CommandError("unexpected PostgreSQL workload output")
        measurements = []
        for value, timing in zip(lines[1::2], lines[2::2], strict=True):
            match = TIMING.fullmatch(timing)
            if match is None:
                raise CommandError("missing PostgreSQL statement duration")
            measurements.append((value, float(match[1])))
        return measurements

    def reachable(self, source: str, target: str) -> bool:
        """Check whether a frontend can reach the database over the data path."""
        result = run_process(
            [
                "docker",
                "exec",
                self.containers[source],
                "pg_isready",
                "-h",
                self.addresses[target],
                "-U",
                "postgres",
                "-t",
                "1",
            ],
            timeout=5,
            check=False,
        )
        if result.returncode not in (0, 1, 2):
            raise CommandError(f"invalid readiness result from {source} to {target}")
        return result.returncode == 0

    def snapshot(self, node: str) -> dict:
        """Observe the local role, write history, and replication progress."""
        query = """
            SELECT json_build_object(
                'role', CASE WHEN pg_is_in_recovery() THEN 'replica' ELSE 'primary' END,
                'timeline', COALESCE(
                    (SELECT received_tli FROM pg_stat_wal_receiver),
                    (SELECT timeline_id FROM pg_control_checkpoint())
                ),
                'wal_source', (SELECT sender_host FROM pg_stat_wal_receiver),
                'version', (SELECT version FROM metadata),
                'commit_lsn', CASE WHEN pg_is_in_recovery()
                    THEN pg_last_wal_replay_lsn() ELSE pg_current_wal_lsn() END
            )
        """
        return json.loads(self.sql(node, node, query))

    def redirect_replica(self, node: str, writer: str) -> None:
        """Point a streaming replica at the current primary."""
        address = self.addresses[writer]
        self._psql(
            node,
            node,
            f"ALTER SYSTEM SET primary_conninfo = 'host={address} user=postgres password={LAB_PASSWORD}'",
            "SELECT pg_reload_conf()",
        )

    def replayed(self, node: str, position: str) -> bool:
        """Check whether a replica has replayed at least the given WAL position."""
        return (
            self.sql(node, node, f"SELECT pg_last_wal_replay_lsn() >= '{position}'::pg_lsn") == "t"
        )

    def promote(self, node: str) -> None:
        """Promote the standby and persist its new timeline."""
        if self.sql(node, node, "SELECT pg_promote(true, 8)") != "t":
            raise CommandError(f"PostgreSQL promotion did not complete on {node}")
        self.sql(node, node, "CHECKPOINT")

    def remove(self, node: str) -> str:
        """Remove one owned container and its disposable volume."""
        container = self.containers[node]
        logs = run_process(["docker", "logs", "--tail", "80", container], check=False)
        run_process(["docker", "rm", "-f", "-v", container])
        del self.containers[node]
        return (logs.stdout + logs.stderr).strip()

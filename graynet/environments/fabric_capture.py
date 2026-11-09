"""Bounded connection observations from router network namespaces."""

import os
import re
import selectors
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager

from graynet.runtime.commands import CommandError

SYN = re.compile(
    r"^(\d+\.\d+)\s+(eth\d+)\s+(In|Out)\s+IP\s+"
    r"([\d.]+)\.(\d+) > ([\d.]+)\.(\d+): Flags \[([S.]+)\]"
)
HTTP_HANDSHAKES = "ip and tcp and (port 8080 or port 8081) and tcp[13] & 2 != 0"


@contextmanager
def capture_packets(namespaces: dict[str, str], expression: str, *, absolute_sequences=False):
    """Collect headers matching a private filter during a finite window."""
    records: dict[str, list[str]] = {}
    with ExitStack() as stack:
        for node, pid in namespaces.items():
            output = stack.enter_context(tempfile.TemporaryFile(mode="w+t"))
            process = stack.enter_context(
                subprocess.Popen(
                    [
                        "nsenter",
                        "-t",
                        pid,
                        "-n",
                        "tcpdump",
                        "--immediate-mode",
                        "-p",
                        "-i",
                        "any",
                        "-n",
                        "-tt",
                        "-l",
                        "-s",
                        "96",
                        *(["-S"] if absolute_sequences else []),
                        expression,
                    ],
                    stdout=output,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )

            def collect(node=node, process=process, output=output):
                if process.poll() is None:
                    process.terminate()
                try:
                    _, stats = process.communicate(timeout=5)
                except subprocess.TimeoutExpired as exc:
                    process.kill()
                    process.communicate()
                    raise CommandError(f"packet capture failed to stop on {node}") from exc
                output.seek(0)
                records[node] = output.read().splitlines()
                if process.returncode != 0 or re.search(
                    r"[1-9]\d* packets dropped by kernel", stats
                ):
                    raise CommandError(f"incomplete packet capture on {node}: {stats.strip()}")

            stack.callback(collect)
            with selectors.DefaultSelector() as ready:
                assert process.stderr is not None
                ready.register(process.stderr, selectors.EVENT_READ)
                banner = b""
                deadline = time.monotonic() + 5
                while b"listening on" not in banner:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not ready.select(timeout=remaining):
                        raise CommandError(f"packet capture did not start on {node}")
                    chunk = os.read(process.stderr.fileno(), 4096)
                    if not chunk:
                        raise CommandError(f"packet capture unavailable on {node}: {banner!r}")
                    banner += chunk
        yield records


def attach_paths(requests: list[dict], captures: dict[str, list[str]]) -> None:
    """Match the observed forward and return handshakes to each request tuple."""
    by_tuple = {}
    for row in requests:
        forward = (row["source"], row["source_port"], row["destination"], row["port"])
        reverse = (row["destination"], row["port"], row["source"], row["source_port"])
        by_tuple[forward] = (row, "forward")
        by_tuple[reverse] = (row, "return")
        row["path_observations"] = []
    for node, lines in captures.items():
        seen = set()
        for line in lines:
            if not (match := SYN.match(line)):
                continue
            timestamp, interface, direction, src, sport, dst, dport, flags = match.groups()
            request = by_tuple.get((src, int(sport), dst, int(dport)))
            if not request:
                continue
            row, leg = request
            if flags != ("S" if leg == "forward" else "S."):
                continue
            key = (row["id"], leg, interface, direction)
            if key not in seen:
                row["path_observations"].append(
                    {
                        "time": float(timestamp),
                        "device": node,
                        "interface": interface,
                        "direction": direction,
                        "leg": leg,
                    }
                )
                seen.add(key)
    for row in requests:
        row["path_observations"].sort(key=lambda hit: hit["time"])

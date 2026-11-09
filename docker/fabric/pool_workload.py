"""Run repeated query bursts over a pool of persistent HTTP connections."""

import argparse
import http.client
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BODY = bytes(32 * 1024)
QUERY_TIMEOUT = 6
WAVE_SPACING = 0.15
WAVE_SIZE = 12
WINDOW_WAVES = 10


class Service(BaseHTTPRequestHandler):
    """Return a fixed size response on the existing connection."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

    def log_message(self, format, *args) -> None:
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 64


def _query(connection: http.client.HTTPConnection) -> tuple[float, dict]:
    started = time.time()
    port = connection.sock.getsockname()[1]
    connection.request("GET", "/query")
    response = connection.getresponse()
    if response.status != 200 or len(response.read()) != len(BODY):
        raise ValueError("query response is incomplete")
    end = time.time()
    return end, {"port": port, "started": started, "ended": end}


class Pool:
    """Select idle connections and return them in completion order."""

    def __init__(self, connections: list[http.client.HTTPConnection], seed: int) -> None:
        self.idle = connections
        self.random = random.Random(seed)
        self.random.shuffle(self.idle)

    def wave(self, executor: ThreadPoolExecutor, count: int, policy: str) -> list[dict]:
        if policy == "random":
            selected = self.random.sample(self.idle, count)
        else:
            selected = self.idle[-count:]
        active = set(selected)
        self.idle = [connection for connection in self.idle if connection not in active]
        done = sorted(
            zip(selected, executor.map(_query, selected), strict=True), key=lambda item: item[1][0]
        )
        self.idle.extend(connection for connection, _ in done)
        return [row for _, (_, row) in done]


def _wait(path: Path) -> str:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if path.exists():
            return path.read_text(encoding="utf-8")
        time.sleep(0.02)
    raise TimeoutError(f"waiting for {path.name}")


def _write(path: Path, data: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    temporary.replace(path)


def exercise(args: argparse.Namespace) -> None:
    """Keep the same connections until the evaluator ends the workload."""
    work = args.output
    work.mkdir()
    ports = range(args.first_port, args.first_port + args.connections)
    connections = [
        http.client.HTTPConnection(
            args.destination, args.port, timeout=QUERY_TIMEOUT, source_address=(args.source, port)
        )
        for port in ports
    ]
    try:
        with ThreadPoolExecutor(max_workers=args.connections) as executor:
            for _ in executor.map(http.client.HTTPConnection.connect, connections):
                pass
            (work / "ready").touch()
            chosen = set(json.loads(_wait(work / "selected.json")))
            active = [
                connection
                for connection in connections
                if connection.sock.getsockname()[1] in chosen
            ]
            if len(active) != len(chosen) or len(active) < WAVE_SIZE:
                raise ValueError("invalid pool selection")
            for connection in set(connections) - set(active):
                connection.close()
            pool = Pool(active, args.seed)
            _write(work / "warmup.json", pool.wave(executor, len(active), args.policy))
            _wait(work / "start")
            with (work / "windows.jsonl").open("w", encoding="utf-8") as log:
                for index in range(args.windows):
                    if (work / "stop").exists():
                        break
                    policy = "random" if (work / "recovery").exists() else args.policy
                    window_start = time.monotonic()
                    epoch = time.time()
                    waves = []
                    for wave in range(WINDOW_WAVES):
                        offset = wave * WAVE_SPACING
                        time.sleep(max(0, window_start + offset - time.monotonic()))
                        waves.append(
                            {
                                "scheduled": epoch + offset,
                                "queries": pool.wave(executor, WAVE_SIZE, policy),
                            }
                        )
                    log.write(json.dumps({"index": index, "waves": waves}) + "\n")
                    log.flush()
    finally:
        for connection in connections:
            connection.close()
        (work / "done").touch()


def main() -> None:
    """Start a query service or a persistent client workload."""
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    server = commands.add_parser("serve")
    server.add_argument("address")
    server.add_argument("port", type=int)
    client = commands.add_parser("exercise")
    client.add_argument("source")
    client.add_argument("destination")
    client.add_argument("port", type=int)
    client.add_argument("output", type=Path)
    client.add_argument("--policy", choices=("mru", "random"), required=True)
    client.add_argument("--first-port", type=int, required=True)
    client.add_argument("--connections", type=int, required=True)
    client.add_argument("--windows", type=int, required=True)
    client.add_argument("--seed", type=int, required=True)
    args = parser.parse_args()
    if args.action == "serve":
        with Server((args.address, args.port), Service) as server:
            server.serve_forever()
    else:
        exercise(args)


if __name__ == "__main__":
    main()

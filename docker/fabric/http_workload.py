"""HTTP workload invoked inside the fabric's owned containers."""

import argparse
import http.client
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DELAY_FILE = Path("/tmp/graynet-http-delay-ms")
RULE_FILE = Path("/tmp/graynet-http-classification")
WORKER_LOG = Path("/tmp/graynet-http-workers.jsonl")
PAYLOAD = b"x" * (64 * 1024)


class Service(BaseHTTPRequestHandler):
    """A service replica with a private processing delay control."""

    def do_GET(self):
        started = time.monotonic()
        if self.path == "/health":
            body = b"ok"
        else:
            try:
                delay = int(DELAY_FILE.read_text())
            except FileNotFoundError:
                delay = 0
            time.sleep(delay / 1000)
            body = PAYLOAD
        processing_ms = round((time.monotonic() - started) * 1000, 2)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # A timed-out client can close before the replica responds.
        if request_id := self.headers.get("X-Request-ID"):
            with Path("/tmp/graynet-http-requests.jsonl").open("a") as log:
                log.write(
                    json.dumps(
                        {
                            "id": request_id,
                            "processing_ms": processing_ms,
                        }
                    )
                    + "\n"
                )

    def log_message(self, format, *args):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 64


class PooledService(Service):
    """Track requests as they pass through the edge classification stage."""

    def do_GET(self):
        if self.path == "/health":
            super().do_GET()
            return
        request_id = self.headers.get("X-Request-ID", "")
        self._event(request_id, "classification_started")
        if self.headers.get("User-Agent", "").endswith(" / mobile"):
            # The affected rule fails to advance this request through classification.
            # It holds a real worker slot until the rule is withdrawn.
            while RULE_FILE.exists():
                time.sleep(0.05)
        self._event(request_id, "classification_finished")
        try:
            super().do_GET()
        finally:
            self._event(request_id, "response_finished")

    @staticmethod
    def _event(request_id: str, stage: str) -> None:
        with WORKER_LOG.open("a") as log:
            log.write(json.dumps({"id": request_id, "stage": stage}) + "\n")


class PooledServer(Server):
    """Serve requests with a fixed number of worker slots."""

    def __init__(self, address, workers: int, *, tcp_nodelay: bool = False):
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.tcp_nodelay = tcp_nodelay
        super().__init__(address, PooledService)

    def get_request(self):
        """Accept a connection using the configured TCP send policy."""
        connection, address = super().get_request()
        if self.tcp_nodelay:
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return connection, address

    def process_request(self, request, client_address):
        self.pool.submit(self.process_request_thread, request, client_address)

    def server_close(self):
        super().server_close()
        self.pool.shutdown(wait=False, cancel_futures=True)


def request(row, timeout, release=None):
    """Make one measured request on a new, identifiable TCP connection."""
    connection = http.client.HTTPConnection(
        row["destination"],
        row["port"],
        timeout=timeout,
        source_address=(row["source"], row["source_port"]),
    )
    if release is not None:
        time.sleep(max(0, release - time.monotonic()))
        row = {**row, "started_at": round(time.time(), 4)}
    started = time.monotonic()
    received = 0
    status = "ok"
    try:
        headers = {"X-Request-ID": row["id"]}
        if user_agent := row.get("user_agent"):
            headers["User-Agent"] = user_agent
        connection.request("GET", "/data", headers=headers)
        response = connection.getresponse()
        received = len(response.read())
        if response.status != 200 or received != len(PAYLOAD):
            status = "http_error"
    except TimeoutError:
        status = "timeout"
    except (OSError, http.client.HTTPException):
        status = "transport_error"
    finally:
        connection.close()
    return {
        **row,
        "status": status,
        "latency_ms": round((time.monotonic() - started) * 1000, 2),
        "bytes_received": received,
    }


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("address")
    serve.add_argument("port", type=int)
    serve.add_argument("--workers", type=int)
    serve.add_argument("--tcp-nodelay", action="store_true")
    batch = commands.add_parser("batch")
    batch.add_argument("requests")
    batch.add_argument("timeout", type=float)
    batch.add_argument("--spacing", type=float)
    batch.add_argument("--offset", type=float, default=0.0)
    args = parser.parse_args()
    if args.command == "serve":
        address = (args.address, args.port)
        if args.tcp_nodelay and not args.workers:
            parser.error("--tcp-nodelay requires --workers")
        service = (
            PooledServer(address, args.workers, tcp_nodelay=args.tcp_nodelay)
            if args.workers
            else Server(address, Service)
        )
        with service as server:
            server.serve_forever()
    else:
        requests = json.loads(args.requests)
        with ThreadPoolExecutor(max_workers=8) as pool:
            started = time.monotonic() + args.offset
            pending = [
                pool.submit(
                    request,
                    row,
                    args.timeout,
                    started + index * args.spacing if args.spacing is not None else None,
                )
                for index, row in enumerate(requests)
            ]
            rows = [future.result() for future in pending]
        print(json.dumps(rows))


if __name__ == "__main__":
    main()

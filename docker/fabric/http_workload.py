"""HTTP workload invoked inside the fabric's owned containers."""

import argparse
import http.client
import json
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DELAY_FILE = Path("/tmp/graynet-http-delay-ms")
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
        connection.request("GET", "/data", headers={"X-Request-ID": row["id"]})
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
    batch = commands.add_parser("batch")
    batch.add_argument("requests")
    batch.add_argument("timeout", type=float)
    batch.add_argument("--spacing", type=float)
    batch.add_argument("--offset", type=float, default=0.0)
    args = parser.parse_args()
    if args.command == "serve":
        with Server((args.address, args.port), Service) as server:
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

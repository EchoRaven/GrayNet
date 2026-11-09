"""Generate short HTTP connections with explicit TCP source ports."""

import json
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Thread

REQUEST = b"GET /health HTTP/1.1\r\nHost: api.graynet.test\r\nConnection: close\r\n\r\n"
RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
DEADLINE_SECONDS = 2.7
CLOSE_ACK_WAIT_SECONDS = 0.25


def serve_connection(connection):
    """Close the response stream and wait for the client to close its side."""
    with connection:
        try:
            with connection.makefile("rb") as request:
                while request.readline(4096) not in (b"\r\n", b""):
                    pass
                connection.sendall(RESPONSE)
                connection.shutdown(socket.SHUT_WR)
                while request.read(4096):
                    pass
        except (BrokenPipeError, ConnectionResetError):
            return


def serve(address, port):
    """Serve the health endpoint and let Linux own the TCP state."""
    with socket.create_server((address, port)) as listener:
        while True:
            connection, _ = listener.accept()
            Thread(target=serve_connection, args=(connection,), daemon=True).start()


def request(row, *, wait_for_close_ack=False):
    """Record the connect and response outcomes for one request."""
    started = time.time()
    status = "ok"
    stage = "connect"
    try:
        with socket.socket() as client:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            client.settimeout(DEADLINE_SECONDS)
            client.bind((row["source"], row["source_port"]))
            client.connect((row["destination"], row["port"]))
            stage = "response"
            client.sendall(REQUEST)
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
            with client.makefile("rb") as response:
                if response.read() != RESPONSE:
                    status = "http_error"
            if wait_for_close_ack:
                # Give Linux time to ACK the server FIN before sending our own FIN.
                time.sleep(CLOSE_ACK_WAIT_SECONDS)
    except TimeoutError:
        status = "timeout"
    except OSError as error:
        status = "transport_error"
        row = {**row, "errno": error.errno}
    ended = time.time()
    return {
        **row,
        "status": status,
        "stage": stage,
        "start": started,
        "end": ended,
        "latency_ms": (ended - started) * 1000,
    }


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve(sys.argv[2], int(sys.argv[3]))
    elif sys.argv[1] in ("requests", "previous"):
        rows = json.loads(sys.argv[2])
        with ThreadPoolExecutor(max_workers=len(rows)) as pool:
            print(
                json.dumps(
                    list(
                        pool.map(
                            lambda row: request(row, wait_for_close_ack=sys.argv[1] == "previous"),
                            rows,
                        )
                    )
                )
            )

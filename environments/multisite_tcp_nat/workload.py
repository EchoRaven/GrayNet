"""Run HTTP requests with an interim reply before uploading a body."""

import json
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Thread

CONTINUE = b"HTTP/1.1 100 Continue\r\n\r\n"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
BODY = b"a" * 512
TIMEOUT_SECONDS = 2.7
ROUTE_MARK = 92


def read_header(stream):
    """Read one HTTP header without waiting for the body."""
    first = stream.readline(4096)
    if not first:
        raise ConnectionError("peer closed before sending headers")
    while stream.readline(4096) not in (b"", b"\r\n"):
        pass
    return first.strip()


def handle(connection):
    """Read one request and return an interim reply before an upload."""
    with connection:
        connection.settimeout(TIMEOUT_SECONDS + 1)
        try:
            with connection.makefile("rb") as request:
                method = read_header(request).split()[0]
                if method == b"POST":
                    connection.sendall(CONTINUE)
                    if request.read(len(BODY)) != BODY:
                        return
                    time.sleep(0.10)
                connection.sendall(OK)
        except (ConnectionError, TimeoutError):
            return


def serve(address, port):
    """Listen for the workload on one replica."""
    with socket.create_server((address, port)) as listener:
        while True:
            connection, _ = listener.accept()
            Thread(target=handle, args=(connection,), daemon=True).start()


def request(row):
    """Record the status and stage of one HTTP request."""
    started = time.time()
    stage, status = "connect", "ok"
    switch_path = row.pop("switch_path")
    try:
        with socket.socket() as client:
            client.settimeout(TIMEOUT_SECONDS)
            client.bind((row["source"], row["source_port"]))
            client.connect((row["destination"], row["port"]))
            stage = "headers"
            headers = (
                f"{row['method']} /api HTTP/1.1\r\nHost: api.graynet.test\r\nConnection: close\r\n"
            )
            if row["method"] == "POST":
                headers += f"Expect: 100-continue\r\nContent-Length: {len(BODY)}\r\n"
            client.sendall((headers + "\r\n").encode())
            with client.makefile("rb") as response:
                if row["method"] == "POST":
                    if read_header(response) != b"HTTP/1.1 100 Continue":
                        raise ValueError("server did not accept the upload")
                    if switch_path:
                        client.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, ROUTE_MARK)
                    stage = "upload"
                    client.sendall(BODY)
                if read_header(response) != b"HTTP/1.1 200 OK" or response.read(2) != b"ok":
                    status = "http_error"
    except ConnectionResetError:
        status = "reset"
    except TimeoutError:
        status = "timeout"
    except OSError:
        status = "transport_error"
    except ValueError:
        status = "http_error"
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
    elif sys.argv[1] == "requests":
        rows = json.loads(sys.argv[2])
        with ThreadPoolExecutor(max_workers=len(rows)) as pool:
            print(json.dumps(list(pool.map(request, rows))))

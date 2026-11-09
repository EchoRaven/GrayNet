"""Measure HTTP framing and response completeness over the data-plane socket."""

import json
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor

TIMEOUT_SECONDS = 4


def request(row):
    """Read the response to EOF and compare it with the declared body length."""
    started = time.time()
    header = b""
    received = 0
    claimed = None
    status_code = None
    outcome = "ok"
    try:
        with socket.socket() as peer:
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
            peer.settimeout(TIMEOUT_SECONDS)
            peer.bind((row["source"], row["source_port"]))
            peer.connect((row["destination"], row["port"]))
            headers = f"{row['method']} /{row['bytes']} HTTP/1.1\r\nHost: api.graynet.test\r\nConnection: close\r\n"
            if row["method"] == "POST":
                headers += "Transfer-Encoding: chunked\r\n"
            payload = (
                headers
                + "\r\n"
                + ("B\r\nHello World\r\n0\r\n\r\n" if row["method"] == "POST" else "")
            )
            peer.sendall(payload.encode())
            time.sleep(0.15)
            with peer.makefile("rb") as response:
                first = response.readline(4096)
                header += first
                status_code = int(first.split()[1])
                while line := response.readline(4096):
                    header += line
                    if line == b"\r\n":
                        break
                    if line.lower().startswith(b"content-length:"):
                        claimed = int(line.split(b":", 1)[1])
                while chunk := response.read(65536):
                    received += len(chunk)
            if status_code != 200 or claimed != row["bytes"]:
                outcome = "http_error"
            elif received != claimed:
                outcome = "incomplete"
    except TimeoutError:
        outcome = "timeout"
    except OSError:
        outcome = "transport_error"
    except (IndexError, ValueError):
        outcome = "http_error"
    ended = time.time()
    return {
        **row,
        "start": started,
        "end": ended,
        "latency_ms": 1000 * (ended - started),
        "status": outcome,
        "status_code": status_code,
        "declared_body_bytes": claimed,
        "received_body_bytes": received,
        "header_bytes": len(header),
        "missed": outcome != "ok" or ended - started > TIMEOUT_SECONDS,
    }


if __name__ == "__main__":
    rows = json.loads(sys.argv[1])
    with ThreadPoolExecutor(max_workers=4) as pool:
        print(json.dumps(list(pool.map(request, rows))))

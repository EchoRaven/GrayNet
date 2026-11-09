"""Serve bounded work, send timed requests, and supervise actual health probes."""

import concurrent.futures
import http.client
import json
import queue
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def request(address: str, port: int, path: str, timeout: float = 4.0) -> dict:
    """Measure one complete response or record its connection error."""
    started = time.time()
    connection = http.client.HTTPConnection(address, port, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        response = connection.getresponse()
        body = response.read().decode()
        return {
            "started": started,
            "latency_ms": (time.time() - started) * 1000,
            "status": response.status,
            "body": body,
        }
    except (OSError, http.client.HTTPException) as error:
        return {
            "started": started,
            "latency_ms": (time.time() - started) * 1000,
            "status": "error",
            "error": str(error),
        }
    finally:
        connection.close()


def command(address: str, port: int, text: str) -> str:
    """Send a private supervisor command to the load balancer."""
    with socket.create_connection((address, port), timeout=2) as stream:
        stream.sendall((text + "\n").encode())
        stream.shutdown(socket.SHUT_WR)
        chunks = []
        while chunk := stream.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks).decode()


def serve(node: str, port: int, workers: int, delay: float) -> None:
    """Serve a fixed amount of work with bounded parallelism."""
    capacity = threading.Semaphore(workers)
    write_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            started = time.time()
            if self.path != "/health":
                with capacity:
                    time.sleep(delay)
            body = node.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            with write_lock:
                with Path("/tmp/service-requests.jsonl").open("a") as log:
                    log.write(
                        json.dumps(
                            {
                                "started": started,
                                "ended": time.time(),
                                "path": self.path,
                                "peer": self.client_address,
                                "node": node,
                            }
                        )
                        + "\n"
                    )

    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


def wave(address: str, port: int, count: int, start: float) -> None:
    """Issue concurrent requests at the shared workload start time."""
    barrier = threading.Barrier(count)

    def send(index: int) -> dict:
        barrier.wait()
        time.sleep(max(0, start - time.time()))
        return {"index": index, **request(address, port, "/work")}

    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
        print(json.dumps(list(pool.map(send, range(count)))))


def supervise(config: dict) -> None:
    """Update membership after actual checks cross the configured thresholds."""
    states = {node: {"fail": 0, "good": 0, "excluded": False} for node in config["checks"]}
    mode = Path("/tmp/check-mode")
    while True:
        enforce = mode.read_text().strip() == "enforce"
        for node, address in config["checks"].items():
            result = request(address, config["port"], "/health", timeout=0.25)
            healthy = result["status"] == 200
            state = states[node]
            state["fail"] = 0 if healthy else state["fail"] + 1
            state["good"] = state["good"] + 1 if healthy else 0
            desired = state["excluded"]
            if not enforce or state["good"] >= 2:
                desired = False
            elif state["fail"] >= 2:
                desired = True
            transition = None
            if desired != state["excluded"]:
                transition = "maint" if desired else "ready"
                reply = command(
                    config["admin"],
                    config["admin_port"],
                    f"set server service/{node} state {transition}",
                )
                if reply.strip():
                    raise RuntimeError(reply)
                state["excluded"] = desired
            with Path("/tmp/health-checks.jsonl").open("a") as log:
                log.write(
                    json.dumps(
                        {
                            "time": time.time(),
                            "node": node,
                            "target": address,
                            "result": result,
                            "enforce": enforce,
                            "excluded": state["excluded"],
                            "transition": transition,
                        }
                    )
                    + "\n"
                )
        time.sleep(0.15)


def supervise_queued(config: dict) -> None:
    """Measure actual check work queued behind slow network requests."""
    pending = queue.Queue(maxsize=config["queue_limit"])
    Path("/tmp/probe-admission.jsonl").touch()
    lock = threading.Lock()
    output_lock = threading.Lock()
    started = time.time()
    state = {
        "last_ok": {node: started for node in config["managed"]},
        "excluded": {node: False for node in config["managed"]},
        "scheduled": 0,
        "dropped": 0,
        "completed": 0,
        "active": 0,
    }

    def log(name: str, row: dict) -> None:
        with output_lock:
            with Path(f"/tmp/{name}.jsonl").open("a") as stream:
                stream.write(json.dumps(row) + "\n")

    def worker(index: int) -> None:
        while True:
            task = pending.get()
            begun = time.time()
            with lock:
                state["active"] += 1
            result = request(
                task["address"], task.get("port", config["port"]), "/health", config["timeout"]
            )
            ended = time.time()
            with lock:
                state["active"] -= 1
                state["completed"] += 1
                if result["status"] == 200 and task["node"] in state["last_ok"]:
                    state["last_ok"][task["node"]] = ended
            log(
                "health-checks",
                {
                    **task,
                    "begun": begun,
                    "ended": ended,
                    "time": ended,
                    "result": result,
                    "queue_ms": (begun - task["scheduled"]) * 1000,
                    "worker": index,
                },
            )
            pending.task_done()

    def scheduler() -> None:
        sequence = 0
        while True:
            for target in config["targets"]:
                sequence += 1
                task = {**target, "id": sequence, "scheduled": time.time()}
                with lock:
                    state["scheduled"] += 1
                try:
                    pending.put_nowait(task)
                except queue.Full:
                    with lock:
                        state["dropped"] += 1
                    log("probe-admission", {**task, "event": "queue_full"})
            time.sleep(config["interval"])

    for index in range(config["workers"]):
        threading.Thread(target=worker, args=(index,), daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    mode = Path("/tmp/check-mode")
    while True:
        enforce = mode.read_text().strip() == "enforce"
        with lock:
            snapshot = {
                key: dict(value) if isinstance(value, dict) else value
                for key, value in state.items()
            }
        now = time.time()
        transitions = []
        for node in config["managed"]:
            desired = enforce and now - snapshot["last_ok"][node] > config["freshness"]
            if desired == snapshot["excluded"][node]:
                continue
            action = "maint" if desired else "ready"
            reply = command(
                config["admin"], config["admin_port"], f"set server service/{node} state {action}"
            )
            if reply.strip():
                raise RuntimeError(reply)
            with lock:
                state["excluded"][node] = desired
            transitions.append(
                {"node": node, "state": action, "last_ok": snapshot["last_ok"][node]}
            )
        snapshot.update(
            {
                "time": now,
                "queue_length": pending.qsize(),
                "transitions": transitions,
                "enforce": enforce,
            }
        )
        temporary = Path("/tmp/checker-state.tmp")
        temporary.write_text(json.dumps(snapshot))
        temporary.replace("/tmp/checker-state.json")
        log("checker-history", snapshot)
        time.sleep(0.05)


if __name__ == "__main__":
    mode, *arguments = sys.argv[1:]
    if mode == "serve":
        serve(arguments[0], int(arguments[1]), int(arguments[2]), float(arguments[3]))
    elif mode == "wave":
        wave(arguments[0], int(arguments[1]), int(arguments[2]), float(arguments[3]))
    elif mode == "supervise_queued":
        supervise_queued(json.loads(arguments[0]))
    elif mode == "supervise":
        supervise(json.loads(arguments[0]))
    elif mode == "command":
        print(command(arguments[0], int(arguments[1]), arguments[2]))
    elif mode == "request":
        timeout = float(arguments[3]) if len(arguments) == 4 else 4.0
        print(json.dumps(request(arguments[0], int(arguments[1]), arguments[2], timeout)))

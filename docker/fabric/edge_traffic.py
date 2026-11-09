"""Generate bounded UDP traffic from a repeating byte schedule."""

import argparse
import json
import os
import socket
import time
from pathlib import Path

PAYLOAD = bytes(1200)
PORT = 5201
SOURCE_PORT = 16000
PID_FILE = Path("/tmp/graynet-edge-traffic.pid")


def receive(address: str) -> None:
    """Drain bulk traffic without sending replies."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        receiver.bind((address, PORT))
        while True:
            receiver.recv(2048)


def send(source: str, destination: str, interval: float, profile: list[int]) -> None:
    """Emit each bin at a steady rate within the bin, retaining partial packets."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.bind((source, SOURCE_PORT))
        sender.connect((destination, PORT))
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        remaining = 0
        next_bin = time.monotonic()
        while True:
            for budget in profile:
                remaining += budget
                count, remaining = divmod(remaining, len(PAYLOAD))
                for packet in range(count):
                    deadline = next_bin + packet * interval / count
                    if (wait := deadline - time.monotonic()) > 0:
                        time.sleep(wait)
                    sender.send(PAYLOAD)
                next_bin = max(next_bin + interval, time.monotonic() - interval)
                if (wait := next_bin - time.monotonic()) > 0:
                    time.sleep(wait)


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    sink = commands.add_parser("receive")
    sink.add_argument("address")
    stream = commands.add_parser("send")
    stream.add_argument("source")
    stream.add_argument("destination")
    stream.add_argument("interval", type=float)
    stream.add_argument("profile")
    args = parser.parse_args()
    if args.command == "receive":
        receive(args.address)
    else:
        send(args.source, args.destination, args.interval, json.loads(args.profile))


if __name__ == "__main__":
    main()

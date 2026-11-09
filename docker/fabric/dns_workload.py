"""Send and answer small DNS A queries over the fabric's data plane."""

import argparse
import json
import socket
import socketserver
import struct
import time

HEADER = struct.Struct("!6H")
QUESTION = b"\x05probe\x07graynet\x04test\x00" + struct.pack("!HH", 1, 1)
ANSWER = struct.pack("!HHHIH4s", 0xC00C, 1, 1, 60, 4, socket.inet_aton("192.0.2.20"))


class Resolver(socketserver.BaseRequestHandler):
    """Answer the pilot's fixed question and record which instance handled it."""

    def handle(self):
        message, endpoint = self.request
        if len(message) != HEADER.size + len(QUESTION) or message[HEADER.size :] != QUESTION:
            return
        transaction, flags, questions, _, _, _ = HEADER.unpack_from(message)
        if questions != 1 or flags & 0x8000:
            return
        endpoint.sendto(
            HEADER.pack(transaction, 0x8180, 1, 1, 0, 0) + QUESTION + ANSWER,
            self.client_address,
        )
        print(json.dumps({"transaction": transaction, "client": self.client_address}), flush=True)


def query(source: str, destination: str, count: int, first_port: int) -> list[dict]:
    rows = []
    for index in range(count):
        transaction = (time.time_ns() + index) & 0xFFFF
        request = HEADER.pack(transaction, 0x0100, 1, 0, 0, 0) + QUESTION
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.bind((source, first_port + index))
            client.connect((destination, 53))
            client.settimeout(0.30)
            started = time.monotonic()
            client.send(request)
            status = "timeout"
            try:
                reply = client.recv(512)
            except (TimeoutError, ConnectionRefusedError):
                pass
            else:
                expected = HEADER.pack(transaction, 0x8180, 1, 1, 0, 0) + QUESTION + ANSWER
                status = "ok" if reply == expected else "invalid_response"
            rows.append(
                {
                    "transaction": transaction,
                    "source_port": client.getsockname()[1],
                    "status": status,
                    "latency_ms": round((time.monotonic() - started) * 1000, 2),
                }
            )
    return rows


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="mode", required=True)
    server = commands.add_parser("serve")
    server.add_argument("address")
    client = commands.add_parser("query")
    client.add_argument("source")
    client.add_argument("destination")
    client.add_argument("count", type=int)
    client.add_argument("first_port", type=int)
    args = parser.parse_args()
    if args.mode == "serve":
        with socketserver.UDPServer((args.address, 53), Resolver) as server:
            server.serve_forever()
    else:
        print(json.dumps(query(args.source, args.destination, args.count, args.first_port)))


if __name__ == "__main__":
    main()

from pathlib import Path

from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_http_body import socket_calls
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_http_body_variants_share_the_public_contract():
    cases = [
        load_case(ROOT / "cases" / f"http_body_{variant}") for variant in ("control", "truncated")
    ]
    tools = [create_fabric_tools(create_backend(case)) for case in cases]
    assert (cases[0].incident, cases[0].environment, cases[0].workload) == (
        cases[1].incident,
        cases[1].environment,
        cases[1].workload,
    )
    assert tools[0].definitions() == tools[1].definitions()
    assert tools[0].call("network_inventory", {}) == tools[1].call("network_inventory", {})


def test_socket_calls_keep_attempted_and_accepted_bytes_separate():
    raw = (
        '1794242039.0 sendto(7<TCP:[10.83.13.2:8094->10.83.21.2:30123]>, "HTTP/1.1"..., '
        "524387, MSG_NOSIGNAL, NULL, 0) = 46237\n"
        "1794242039.1 shutdown(7<TCP:[10.83.13.2:8094->10.83.21.2:30123]>, SHUT_WR) = 0\n"
    )
    send, close = socket_calls(raw)
    assert (send["requested_bytes"], send["return_value"]) == (524387, 46237)
    assert (send["peer"], send["peer_port"]) == ("10.83.21.2", 30123)
    assert close["operation"] == "shutdown" and close["requested_bytes"] is None


def test_reusable_response_validation_checks_actual_accepted_bytes():
    workload = create_backend(load_case(ROOT / "cases/http_body_truncated")).responses
    source = workload.hosts[workload.clients[0]].address
    destination = workload.hosts[workload.target].address
    row = {
        "replica": workload.target,
        "source": source,
        "source_port": 31001,
        "destination": destination,
        "method": "POST",
        "bytes": workload.large_bytes,
        "missed": True,
        "status_code": 200,
        "declared_body_bytes": workload.large_bytes,
        "received_body_bytes": 32000,
        "header_bytes": 100,
    }
    calls = [
        {
            "peer": source,
            "peer_port": 31001,
            "time": 1.0,
            "operation": "sendto",
            "return_value": 32100,
        },
        {
            "peer": source,
            "peer_port": 31001,
            "time": 2.0,
            "operation": "shutdown",
            "return_value": 0,
        },
    ]
    window = {
        "requests": [row],
        "socket_calls": {workload.target: calls},
        "packets": [
            {
                "device": workload.target,
                "source": destination,
                "destination": source,
                "destination_port": 31001,
                "flags": "F.",
            }
        ],
    }
    assert not workload.check_window("incident", window, True)
    calls[0]["return_value"] -= 1
    assert "incident:socket_bytes_do_not_match_client" in workload.check_window(
        "incident", window, True
    )

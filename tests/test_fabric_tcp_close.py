from pathlib import Path

import pytest

from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_tcp_close import tcp_packets
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("family", "variants"),
    [
        ("tcp_close", ("control", "stale", "filter", "combined")),
        ("tcp_nat", ("paired_control", "paired_permissive", "combined")),
        ("tcp_nat", ("control", "permissive", "untranslated", "discarded")),
    ],
)
def test_matched_transport_variants_have_the_same_public_inputs(family, variants):
    cases = [load_case(ROOT / "cases" / f"{family}_{name}") for name in variants]
    tools = [create_fabric_tools(create_backend(case)) for case in cases]
    for case, tool in zip(cases, tools, strict=True):
        assert (case.incident, case.environment, case.workload) == (
            cases[0].incident,
            cases[0].environment,
            cases[0].workload,
        )
        assert tool.definitions() == tools[0].definitions()
        assert tool.call("network_inventory", {}) == tools[0].call("network_inventory", {})


def test_capture_keeps_the_s_sequence_and_the_unrelated_ack():
    lines = [
        "1794222042.744901 reuse-uplink Out IP 10.83.11.10.41040 > 10.83.23.2.8092: "
        "Flags [S], seq 3427694610, win 64240, length 0",
        "1794222042.745095 eth1 Out IP 10.83.23.2.8092 > 10.83.11.10.41040: "
        "Flags [.], ack 3370332577, win 512, length 0",
    ]
    syn, ack = tcp_packets({"tap": lines})
    assert (syn["interface"], syn["flags"], syn["sequence"]) == ("reuse-uplink", "S", 3427694610)
    assert (ack["destination_port"], ack["flags"], ack["ack"]) == (41040, ".", 3370332577)


def test_virtual_address_packets_remain_visible_at_the_client():
    case = load_case(ROOT / "cases/tcp_nat_untranslated")
    backend = create_backend(case)
    backend.evidence["phases"] = {
        "incident": {
            "windows": [
                {
                    "packets": [
                        {
                            "device": "iad-client1",
                            "source": "198.18.1.80",
                            "destination": "10.83.11.10",
                            "source_port": 8093,
                            "destination_port": 37501,
                            "flags": "P.",
                        }
                    ]
                }
            ]
        }
    }
    result = create_fabric_tools(backend).call(
        "packet_headers",
        {
            "phase": "incident",
            "window": 1,
            "replica": "ord-api",
            "device": "iad-client1",
            "client_port": 37501,
        },
    )
    assert len(result["headers"]) == 1
    assert result["headers"][0]["source"] == "198.18.1.80"

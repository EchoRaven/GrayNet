from pathlib import Path

from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_tcp_close import tcp_packets
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_matched_tcp_close_variants_have_the_same_public_inputs():
    cases = [
        load_case(ROOT / "cases" / f"tcp_close_{name}")
        for name in ("control", "stale", "filter", "combined")
    ]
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

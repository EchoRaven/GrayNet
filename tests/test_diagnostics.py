import json

import pytest

from graynet.diagnostics import PrimaryCongestionDiagnostics, SmokeDiagnosisAgent


def test_diagnostics_rejects_non_agent_nodes() -> None:
    tools = PrimaryCongestionDiagnostics()
    with pytest.raises(ValueError, match="not allowed"):
        tools._query("load-client", ["ps"])
    with pytest.raises(ValueError, match="not allowed"):
        tools._query("r1", ["sh", "-c", "cat /etc/frr/frr.conf"])
    with pytest.raises(ValueError, match="only on routers"):
        tools.bgp_peers("user-client")


def test_smoke_agent_uses_observations_without_answer_key(monkeypatch: pytest.MonkeyPatch) -> None:
    tools = PrimaryCongestionDiagnostics()
    bgp = {"peers": {"10.12.0.2": {"state": "Established"}, "10.12.1.2": {"state": "Established"}}}
    iperf = {"end": {"sum_received": {"bits_per_second": 5_000_000}}}
    queue = iter((
        "qdisc tbf 1: root\n Sent 1 bytes 1 pkt (dropped 2, overlimits 10 requeues 0)",
        "qdisc tbf 1: root\n Sent 2 bytes 2 pkt (dropped 3, overlimits 20 requeues 0)",
    ))

    def fake_query(node: str, args: list[str], **kwargs: object) -> str:
        if args[0] == "vtysh":
            return json.dumps(bgp)
        if args[0] == "ip":
            return "10.2.0.2 via 10.12.0.2 dev eth3"
        if args[0] == "tc":
            return next(queue)
        return json.dumps(iperf)

    monkeypatch.setattr(tools, "_query", fake_query)
    answer = SmokeDiagnosisAgent(tools).diagnose("Users report poor throughput")
    assert answer.detected
    assert answer.component == "r1-r2-primary"
    assert answer.mechanism == "congestion"
    assert [call["tool"] for call in tools.trace] == [
        "bgp_peers", "route_to_server", "primary_queue", "throughput_probe", "primary_queue",
    ]


def test_smoke_agent_does_not_label_a_slow_probe_without_queue_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    tools = PrimaryCongestionDiagnostics()
    monkeypatch.setattr(tools, "bgp_peers", lambda router: {"primary": "Established", "backup": "Established"})
    monkeypatch.setattr(tools, "route_to_server", lambda: "via 10.12.0.2 dev eth3")
    monkeypatch.setattr(tools, "primary_queue", lambda: {"dropped": 0, "overlimits": 0})
    monkeypatch.setattr(tools, "throughput_probe", lambda: 5.0)
    assert not SmokeDiagnosisAgent(tools).diagnose("Slow traffic").detected

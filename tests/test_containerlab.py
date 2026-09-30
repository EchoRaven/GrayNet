from dataclasses import replace
from pathlib import Path

import pytest

from graynet.case import load_case
from graynet.containerlab import BackendCommandError, ContainerlabCongestionBackend


CASE = load_case(Path(__file__).parent.parent / "cases" / "primary_congestion")


def test_first_backend_accepts_only_its_case_layout() -> None:
    backend = ContainerlabCongestionBackend(CASE)
    assert backend.duration == 4
    with pytest.raises(ValueError, match="only supports"):
        ContainerlabCongestionBackend(replace(CASE, fault={**CASE.fault, "server": "user-server"}))
    with pytest.raises(ValueError, match="fault duration"):
        ContainerlabCongestionBackend(replace(CASE, fault={**CASE.fault, "duration_seconds": 20}))


def test_parses_queue_and_cross_traffic_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = ContainerlabCongestionBackend(CASE)
    def fake_docker(node: str, *args: str, **kwargs: object) -> str:
        if node == "r1":
            return "qdisc tbf 8004: root rate 40Mbit\n Sent 100 bytes 1 pkt (dropped 7, overlimits 42 requeues 0)\n"
        return '[{"stats64":{"tx":{"bytes":123456},"rx":{"bytes":654321}}}]'

    monkeypatch.setattr(backend, "_docker", fake_docker)
    assert backend._qdisc() == {"dropped": 7, "overlimits": 42}
    assert backend._host_bytes("load-client", "tx") == 123456
    assert backend._host_bytes("load-server", "rx") == 654321


def test_rejects_missing_queue_or_bad_counter_output(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = ContainerlabCongestionBackend(CASE)
    monkeypatch.setattr(backend, "_docker", lambda *args, **kwargs: "qdisc noqueue 0: root")
    with pytest.raises(BackendCommandError, match="shaper is absent"):
        backend._qdisc()
    with pytest.raises(BackendCommandError, match="interface counters"):
        backend._host_bytes("load-client", "tx")


def test_healthy_control_reuses_the_actual_frr_configuration():
    control = load_case(Path(__file__).parent.parent / "cases" / "healthy_control")
    backend = ContainerlabCongestionBackend(control)
    assert backend.is_control and backend.rate == 0
    assert control.environment == CASE.environment


def test_agent_deadline_extends_the_sustained_fault_window():
    backend = ContainerlabCongestionBackend(CASE)
    backend.reserve_agent_window(300)
    assert backend.fault_duration > 300 + CASE.validation.min_samples * backend.duration

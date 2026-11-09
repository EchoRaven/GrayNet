from pathlib import Path

import pytest

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_capture import attach_paths
from graynet.environments.fabric_congestion import udp_egress_packets
from graynet.evaluation.fabric_diagnosis import score_fabric_diagnosis, service_impact
from graynet.evaluation.reporting import summarize
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import FabricTools

ROOT = Path(__file__).resolve().parents[1]


def test_fabric_capture_matches_exact_connection_and_direction():
    row = {
        "id": "req-00001",
        "source": "10.70.1.2",
        "source_port": 21000,
        "destination": "10.70.3.2",
        "port": 8080,
    }
    forward = "123.1 eth1 In IP 10.70.1.2.21000 > 10.70.3.2.8080: Flags [S], seq 100"
    wrong_port = forward.replace(".21000", ".21001")
    reverse = "123.2 eth1 Out IP 10.70.3.2.8080 > 10.70.1.2.21000: Flags [S.], seq 200"
    attach_paths([row], {"spine2": [reverse, forward, forward, wrong_port]})
    assert [(hit["device"], hit["leg"], hit["direction"]) for hit in row["path_observations"]] == [
        ("spine2", "forward", "In"),
        ("spine2", "return", "Out"),
    ]


def test_udp_calibration_uses_observed_stream_egress_and_exact_tuple():
    sent = "123.1 eth2 Out IP 10.70.4.18.16001 > 10.70.2.2.5201: UDP, length 1200"
    incoming = sent.replace("eth2 Out", "eth4 In")
    unrelated = sent.replace("10.70.2.2", "10.70.1.2").replace("16001", "16003")
    assert udp_egress_packets([sent, incoming, unrelated], "10.70.4.18", "10.70.2.2", 16001) == {
        "eth2": [sent]
    }


@pytest.mark.parametrize(
    "directory", sorted((ROOT / "cases").glob("fabric_*")), ids=lambda p: p.name
)
def test_fabric_cases_share_the_same_public_inventory(directory):
    case = load_case(directory)
    backend = create_backend(case)
    control = load_case(ROOT / "cases" / "fabric_control")
    assert case.incident == control.incident
    assert case.environment == control.environment
    assert backend.integrity["passed"]
    tools = FabricTools(backend)
    inventory = tools.call("network_inventory", {})
    assert len(inventory["hosts"]) == 8
    assert len(inventory["links"]) == 16
    with pytest.raises(ValueError, match="unknown tool"):
        tools.call("run_command", {"node": "leaf1", "argv": ["nft", "list", "ruleset"]})
    with pytest.raises(ValueError, match="trace limit"):
        tools.call("trace_requests", {"request_ids": ["req-1"] * 13})


def _metrics(phase, misses, identifier):
    return {
        "tool": "request_metrics",
        "status": "completed",
        "observation_id": identifier,
        "result": {
            "phase": phase,
            "group_by": "all",
            "deadline_ms": 30,
            "allowed_miss_fraction": 0.1,
            "groups": {"all": [{"requests": 128, "misses": miss} for miss in misses]},
        },
    }


def test_fabric_correct_label_without_network_support_gets_no_credit():
    baseline = _metrics("baseline", [0, 0, 1], "obs-0001")
    incident = _metrics("incident", [20, 21, 25], "obs-0002")
    answer = FabricDiagnosis(
        True, ("replica:api1",), "api1", None, "The replica is slow.", ("obs-0001", "obs-0002")
    )
    result = score_fabric_diagnosis(
        answer,
        [baseline, incident],
        expected_impact=True,
        expected_scope=("replica:api1",),
        expected_component="api1",
        expected_mechanism="delay",
    )
    assert result.service_impact == "correct"
    assert result.affected_traffic == result.fault_location == "unsupported"
    assert result.mechanism == "uncertain"


def test_fabric_mixed_service_windows_do_not_support_a_definite_answer():
    baseline = _metrics("baseline", [0, 0, 0], "obs-0001")
    incident = _metrics("incident", [20, 1, 25], "obs-0002")
    answer = FabricDiagnosis(True, None, None, None, "An incident.", ("obs-0001", "obs-0002"))
    result = score_fabric_diagnosis(
        answer,
        [baseline, incident],
        expected_impact=True,
        expected_scope=("replica:api1",),
        expected_component="api1",
        expected_mechanism="delay",
    )
    assert result.service_impact == "unsupported"


@pytest.mark.parametrize(("misses", "expected"), [(4, False), (16, True)])
def test_service_metrics_grouped_by_service_support_overall_impact(misses, expected):
    baseline = _metrics("baseline", [0, 0, 0], "obs-0001")
    incident = _metrics("incident", [0, 0, 0], "obs-0002")
    for entry, count in ((baseline, 0), (incident, misses)):
        entry["result"].update(
            group_by="service",
            groups={
                "api": [{"requests": 16, "misses": count} for _ in range(3)],
                "catalog": [{"requests": 112, "misses": 0} for _ in range(3)],
            },
        )
    assert service_impact([baseline, incident]) is expected


def test_fabric_score_stays_out_of_legacy_classification_rates():
    run = {"status": "valid", "agent_status": "completed", "fabric_evaluation": {}}
    report = summarize([{"run": run}, {"run": run, "agent": {"uses_model": True}}])
    assert report["excluded"]["fabric_walkthrough"] == 1
    assert report["excluded"]["fabric_live"] == 1
    assert report["agents"] == []


@pytest.mark.parametrize("tool", ["trace_requests", "http_probe"])
def test_prefix_route_only_controls_credit_for_the_exact_scope(tool):
    def request(identifier, service, source, destination, rack, status):
        return {
            "id": identifier,
            "service": service,
            "client_rack": source,
            "replica": identifier,
            "replica_rack": rack,
            "destination": destination,
            "latency_ms": 10 if status == "ok" else 450,
            "status": status,
            "processing_ms": None,
            "path_observations": [
                {"device": "spine1", "leg": "forward", "direction": "In"},
                {"device": "spine1", "leg": "forward", "direction": "Out"},
                {"device": rack, "leg": "forward", "direction": "In"},
            ],
        }

    baseline = _metrics("baseline", [0, 0, 0], "obs-0001")
    incident = _metrics("incident", [64, 64, 64], "obs-0002")
    packets = {
        "tool": tool,
        "status": "completed",
        "observation_id": "obs-0003",
        "result": {
            "deadline_ms": 30,
            "requests": [
                request("api1", "api", "leaf1", "10.70.3.2", "leaf3", "timeout"),
                request("aux1", "catalog", "leaf1", "10.70.3.18", "leaf3", "timeout"),
                request("api2", "api", "leaf1", "10.70.4.2", "leaf4", "ok"),
                request("aux2", "catalog", "leaf1", "10.70.4.18", "leaf4", "ok"),
            ],
        },
    }
    routes = {
        "tool": "device_observations",
        "status": "completed",
        "observation_id": "obs-0004",
        "arguments": {"node": "spine1", "view": "show_routes"},
        "result": {"exit_code": 0, "stdout": '{"10.70.3.0/24": [{}]}'},
    }
    trace = [baseline, incident, packets, routes]
    for cited, scope_grade in (
        (("obs-0001", "obs-0002", "obs-0003"), "unsupported"),
        (("obs-0001", "obs-0002", "obs-0003", "obs-0004"), "correct"),
    ):
        answer = FabricDiagnosis(
            True,
            ("destination-prefix:10.70.3.0/24",),
            "leaf3",
            "packet_loss",
            "Both services lose packets on the destination rack.",
            cited,
        )
        score = score_fabric_diagnosis(
            answer,
            trace,
            expected_impact=True,
            expected_scope=answer.affected_traffic,
            expected_component="leaf3",
            expected_mechanism="packet_loss",
        )
        assert score.service_impact == score.fault_location == score.mechanism == "correct"
        assert score.affected_traffic == scope_grade
    if tool == "trace_requests":
        # Older recordings have TCP outcomes but no deadline field on a trace.
        del packets["result"]["deadline_ms"]
        answer = FabricDiagnosis(
            None,
            None,
            "leaf3",
            "packet_loss",
            "Both services lose packets on the destination rack.",
            ("obs-0003",),
        )
        score = score_fabric_diagnosis(
            answer,
            trace,
            expected_impact=True,
            expected_scope=("destination-prefix:10.70.3.0/24",),
            expected_component="leaf3",
            expected_mechanism="packet_loss",
        )
        assert score.fault_location == score.mechanism == "correct"


def test_http_probe_limits_targets_count_and_session_budget(monkeypatch):
    backend = create_backend(load_case(ROOT / "cases" / "fabric_control"))
    tools = FabricTools(backend)
    calls = []

    def probe(client, replica, count):
        calls.append((client, replica, count))
        return {"requests": [{"path_observations": [{"time": 123, "device": "spine1"}]}]}

    monkeypatch.setattr(backend, "probe_http", probe)
    arguments = {"client": "client1", "replica": "api1", "count": 6}
    for invalid in ({"client": "spine1"}, {"replica": "192.0.2.1"}, {"count": 7}, {"count": True}):
        with pytest.raises(ValueError, match="managed client"):
            tools.call("http_probe", arguments | invalid)
    for _ in range(8):
        assert tools.call("http_probe", arguments)["requests"] == [
            {"path_observations": [{"device": "spine1"}]}
        ]
    with pytest.raises(ValueError, match="budget exhausted"):
        tools.call("http_probe", arguments)
    assert calls == [("client1", "api1", 6)] * 8

from pathlib import Path

import pytest

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_capture import attach_paths
from graynet.environments.fabric_congestion import udp_egress_packets
from graynet.evaluation.fabric_diagnosis import score_fabric_diagnosis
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


def test_fabric_score_stays_out_of_legacy_classification_rates():
    report = summarize(
        [{"run": {"status": "valid", "agent_status": "completed", "fabric_evaluation": {}}}]
    )
    assert report["excluded"]["fabric_walkthrough"] == 1
    assert report["agents"] == []

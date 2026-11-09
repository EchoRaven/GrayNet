import json
from pathlib import Path

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_pool import packets_by_port
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_pool_variants_share_alert_and_tool_contract():
    cases = [
        load_case(ROOT / "cases" / f"pool_{name}") for name in ("steady", "random", "sustained")
    ]
    assert len({(case.incident, case.environment) for case in cases}) == 1
    tools = [create_fabric_tools(create_backend(case)) for case in cases]
    assert all(tool.definitions() == tools[0].definitions() for tool in tools)
    assert all(
        tool.call("network_inventory", {}) == tools[0].call("network_inventory", {})
        for tool in tools
    )


def test_pool_capture_keeps_only_response_packets_on_the_monitored_egress():
    captures = {
        "iad-s1": [
            "100.1 eth1 Out IP 10.0.0.1.8090 > 10.0.0.2.23000: Flags [S.]",
            "100.2 eth2 Out IP 10.0.0.1.8090 > 10.0.0.2.23000: Flags [S.]",
            "100.2 eth1 In IP 10.0.0.1.8090 > 10.0.0.2.23000: Flags [S.]",
        ],
        "iad-s2": ["100.3 eth1 Out IP 10.0.0.1.8090 > 10.0.0.2.23001: Flags [S.]"],
    }
    assert packets_by_port(captures, {"iad-s1": "eth1", "iad-s2": "eth1"}) == {
        23000: {"iad-s1:eth1": [100.1]},
        23001: {"iad-s2:eth1": [100.3]},
    }


def test_pool_rubric_requires_a_diagnosis_of_the_feedback(tmp_path):
    class Model:
        identity = {"driver": "fixture", "model": "judge-test"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key == "cause.feedback" else "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0001"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    answer = FabricDiagnosis(
        True, ("iad-client1",), "iad-s1:eth1", "congestion", "One queue was full.", ("obs-0001",)
    )
    result = judge_fabric(
        Model(),
        tmp_path / "judge",
        {"anomaly": True, "pool": True, "diagnosis": "The pool sustained the congestion."},
        answer,
        [
            {
                "observation_id": "obs-0001",
                "tool": "path_history",
                "status": "completed",
                "result": {},
            }
        ],
        incident="Queries are slow.",
        environment="Two equal cost paths.",
    ).judgment
    assert result is not None
    assert not result.passed
    assert result.required_checks_failed == ("cause.feedback",)

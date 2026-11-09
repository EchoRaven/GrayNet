import json
from pathlib import Path

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_dns import attach_dns_paths
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_dns_variants_share_public_alert_and_tools():
    cases = [
        load_case(ROOT / "cases" / f"dns_{name}")
        for name in ("control", "leak", "hijack", "overlap")
    ]
    assert len({(case.incident, case.environment) for case in cases}) == 1
    tools = [create_fabric_tools(create_backend(case)) for case in cases]
    assert all(tool.definitions() == tools[0].definitions() for tool in tools)
    assert all(
        tool.call("network_inventory", {}) == tools[0].call("network_inventory", {})
        for tool in tools
    )


def test_dns_capture_distinguishes_query_and_response_legs():
    rows = [{"source": "10.83.11.2", "source_port": 20001, "destination": "10.88.0.53"}]
    attach_dns_paths(
        rows,
        {
            "iad-l1": [
                "100.3 eth3 Out IP 10.88.0.53.53 > 10.83.11.2.20001: 1 q: A? probe",
                "100.1 eth3 In IP 10.83.11.2.20001 > 10.88.0.53.53: 1+ A? probe",
                "100.2 eth3 Out IP 10.88.0.53.53 > 10.83.11.2.20002: 2 q: A? probe",
            ]
        },
    )
    assert [(row["leg"], row["direction"]) for row in rows[0]["path"]] == [
        ("query", "In"),
        ("response", "Out"),
    ]


def test_dns_overlap_rubric_requires_the_indirect_blackhole(tmp_path):
    class Model:
        identity = {"driver": "fixture", "model": "judge-test"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key == "interaction.scope" else "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0001"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    answer = FabricDiagnosis(
        True,
        ("ord-client1",),
        "ord-b2",
        "routing",
        "An unauthorized route dropped queries.",
        ("obs-0001",),
    )
    grade = judge_fabric(
        Model(),
        tmp_path / "judge",
        {
            "anomaly": True,
            "dns_faults": ["leak", "hijack", "interaction"],
            "diagnosis": "The leak exposes more clients to the hijack.",
        },
        answer,
        [{"observation_id": "obs-0001", "tool": "dns_route", "status": "completed", "result": {}}],
        incident="DNS timeouts.",
        environment="Three sites.",
    ).judgment
    assert grade is not None
    assert not grade.passed
    assert grade.required_checks_failed == ("interaction.scope",)

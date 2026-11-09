import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_operations import combined_requests
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import CaseFormatError, load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_operations_variants_share_context_and_tools():
    names = ("control", "background", "response", "incidental")
    cases = [load_case(ROOT / "cases" / f"operations_{name}") for name in names]
    tools = [create_fabric_tools(create_backend(case)) for case in cases]
    for case, tool in zip(cases[1:], tools[1:], strict=True):
        assert (case.incident, case.environment, case.workload) == (
            cases[0].incident,
            cases[0].environment,
            cases[0].workload,
        )
        assert tool.definitions() == tools[0].definitions()
        assert tool.call("network_inventory", {}) == tools[0].call("network_inventory", {})


def test_response_target_does_not_change_public_ids_or_inventory():
    case = load_case(ROOT / "cases/operations_control")
    other = replace(case, workload={**case.workload, "response_site": "sjc"})
    left, right = [create_backend(item) for item in (case, other)]
    assert left.responses.rows("iad-client1") == right.responses.rows("iad-client1")
    assert create_fabric_tools(left).call("network_inventory", {}) == create_fabric_tools(
        right
    ).call("network_inventory", {})


def test_incomplete_body_remains_a_miss_with_status_200():
    rows = combined_requests(
        {
            "requests": [{"status": 200, "latency_ms": 40}],
            "responses": {"requests": [{"status_code": 200, "missed": True}]},
        }
    )
    assert [(row["service"], row["missed"]) for row in rows] == [
        ("catalog", False),
        ("responses", True),
    ]


def test_operations_healthy_reference_rejects_insufficient_checker_capacity():
    case = load_case(ROOT / "cases/operations_background")
    with pytest.raises(ValueError, match="service reference"):
        create_backend(replace(case, workload={**case.workload, "checker_workers": 2}))


def test_incidental_fault_exception_does_not_apply_to_other_fabric_cases(tmp_path):
    fixture = ROOT / "tests/fixtures/sustained_congestion"
    data = yaml.safe_load((fixture / "scenario.yaml").read_text())
    data["workload"]["kind"] = "http_fabric"
    data["ground_truth"] = {"anomaly": False, "component": None, "mechanism": None}
    data["validation"].update(effect="stable", direction=None)
    (tmp_path / "scenario.yaml").write_text(yaml.safe_dump(data))
    (tmp_path / "topology.clab.yml").touch()
    (tmp_path / "incident.md").write_text("Check the service.")
    with pytest.raises(CaseFormatError, match="healthy control"):
        load_case(tmp_path)


def test_operations_judge_requires_both_active_causes(tmp_path):
    class Model:
        identity = {"model": "fixture"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key.startswith("response.") else "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0001"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    result = judge_fabric(
        Model(),
        tmp_path / "judge",
        {
            "anomaly": True,
            "service_violation": True,
            "operations_faults": ["checker", "response"],
            "diagnosis": "Checking starvation delays catalog; a separate server closes incomplete responses.",
        },
        FabricDiagnosis(
            True,
            ("catalog",),
            "iad-client1",
            "checking starvation",
            "The checker removed serving capacity.",
            ("obs-0001",),
        ),
        [
            {
                "observation_id": "obs-0001",
                "tool": "checker_activity",
                "status": "completed",
                "result": {},
            }
        ],
        incident="Some requests fail.",
        environment="Catalog and response services share the network.",
    ).judgment
    assert result is not None and not result.passed
    assert set(result.required_checks_failed) == {"response.origin", "response.cause"}

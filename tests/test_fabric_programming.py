import json
from pathlib import Path

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_programming import FORWARD, RETURN
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_programming_controls_share_public_inputs():
    cases = [load_case(ROOT / "cases" / f"programming_{name}") for name in ("control", "both")]
    assert (cases[0].incident, cases[0].environment) == (cases[1].incident, cases[1].environment)
    healthy, paired = [create_fabric_tools(create_backend(case)) for case in cases]
    assert healthy.definitions() == paired.definitions()
    assert healthy.call("network_inventory", {}) == paired.call("network_inventory", {})


def test_programming_validation_distinguishes_a_missing_reply():
    backend = create_backend(load_case(ROOT / "cases/programming_both"))
    request = {
        "source": backend.new_client.address,
        "destination": backend.new_service.address,
        "path_observations": [
            {"device": backend.programmers[FORWARD], "leg": FORWARD, "direction": "In"},
            {"device": backend.programmers[FORWARD], "leg": FORWARD, "direction": "Out"},
            {"device": backend.programmers[RETURN], "leg": RETURN, "direction": "In"},
        ],
    }
    assert backend._blocking_legs(request, (FORWARD, RETURN)) == (RETURN,)


def test_programming_judge_requires_both_directions(tmp_path):
    class Model:
        identity = {"model": "fixture"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key.startswith("return.") else "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0001"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    answer = FabricDiagnosis(
        True,
        ("10.91.2.9 via iad-s1",),
        "iad-s1",
        "forward route absent",
        "SYN packets to the service stop at iad-s1.",
        ("obs-0001",),
    )
    score = judge_fabric(
        Model(),
        tmp_path / "judge",
        {
            "anomaly": True,
            "diagnosis": "Forward packets and reply packets stop on different spines.",
            "programming_gaps": [FORWARD, RETURN],
        },
        answer,
        [
            {
                "observation_id": "obs-0001",
                "tool": "trace_requests",
                "status": "completed",
                "result": {},
            }
        ],
        incident="Some catalog requests timed out.",
        environment="Two paths connect the catalog frontend and service.",
    ).judgment
    assert score is not None
    assert not score.passed
    assert set(score.required_checks_failed) == {"return.location", "return.cause"}

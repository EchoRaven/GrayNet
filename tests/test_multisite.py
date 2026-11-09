import json
from pathlib import Path

from graynet.environments.fabric import FabricBackend
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import FabricTools

ROOT = Path(__file__).resolve().parents[1]


def test_multisite_variants_share_public_inputs():
    names = ("control", "detour", "worker_stall", "overlap")
    cases = [load_case(ROOT / "cases" / f"multisite_{name}") for name in names]
    backends = [FabricBackend(case) for case in cases]
    assert {backend.environment_sha256 for backend in backends} == {backends[0].environment_sha256}
    first = backends[0]
    assert len(first.network.policy.routers) == 18
    assert len(first.clients) == 6 and len(first.replicas) == 6
    assert all(
        FabricTools(backend).definitions() == FabricTools(first).definitions()
        for backend in backends
    )
    assert [
        (backend.multisite.want_detour, backend.multisite.want_stall) for backend in backends
    ] == [
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ]


def test_multisite_rubric_requires_both_causes(tmp_path):
    from graynet.agents.base import FabricDiagnosis

    class Model:
        identity = {"driver": "fixture", "model": "judge-test"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key.startswith("application.") else "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0001"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    observation = {
        "observation_id": "obs-0001",
        "tool": "request_metrics",
        "status": "completed",
        "result": {},
    }
    answer = FabricDiagnosis(True, None, "sjc-b2:eth3", "routing", "One cause.", ("obs-0001",))
    grade = judge_fabric(
        Model(),
        tmp_path / "judge",
        {
            "anomaly": True,
            "diagnosis": "Two causes.",
            "multisite_faults": ["network", "application"],
        },
        answer,
        [observation],
        incident="HTTP requests are slow.",
        environment="Three sites.",
    ).judgment
    assert grade is not None
    assert not grade.passed
    assert set(grade.required_checks_failed) == {
        "application.location",
        "application.cause",
        "application.scope",
    }

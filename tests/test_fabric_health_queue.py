import json
from pathlib import Path

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_health_queue import CHECK_QUEUE_LIMIT, CHECK_WORKERS
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def queue_backend():
    return create_backend(load_case(ROOT / "cases/check_queue_backlog"))


def checker_phase(backend):
    return {
        "checker": [
            {
                "time": 100 + index,
                "active": CHECK_WORKERS,
                "queue_length": CHECK_QUEUE_LIMIT,
                "dropped": index,
                "last_ok": {node: 90 for node in backend.managed},
            }
            for index in range(20)
        ],
        "admissions": [{"node": backend.large, "event": "queue_full"}],
        "checks": [
            {"node": "discovery-00", "result": {"status": "error", "latency_ms": 501}},
            {
                "node": backend.large,
                "result": {"status": 200, "latency_ms": 5, "body": backend.large},
            },
        ],
    }


def test_queue_variants_have_the_same_public_inputs():
    cases = [load_case(ROOT / "cases" / f"check_queue_{name}") for name in ("control", "backlog")]
    tools = [create_fabric_tools(create_backend(case)) for case in cases]
    assert (cases[0].incident, cases[0].environment, cases[0].workload) == (
        cases[1].incident,
        cases[1].environment,
        cases[1].workload,
    )
    assert tools[0].definitions() == tools[1].definitions()
    assert tools[0].call("network_inventory", {}) == tools[1].call("network_inventory", {})
    inventory = tools[0].call("network_inventory", {})
    assert all(
        target["address"] != inventory["replicas"][node]["address"]
        for node in inventory["health_targets"]
        for target in inventory["check_jobs"]
        if target["target"].startswith("discovery-")
    )


def test_checker_admission_requires_delayed_catalog_checks():
    backend = queue_backend()
    data = checker_phase(backend)
    backend.evidence["phases"]["incident"] = data
    assert not backend._check_checker("incident", gap=True)
    data["admissions"] = [{"node": "discovery-00", "event": "queue_full"}]
    assert "incident:missing_delayed_managed_checks" in backend._check_checker("incident", gap=True)


def test_checker_admission_rejects_a_failed_catalog_endpoint():
    backend = queue_backend()
    data = checker_phase(backend)
    backend.evidence["phases"]["incident"] = data
    data["checks"][-1]["result"]["status"] = "error"
    assert "incident:managed_check_network_failure" in backend._check_checker("incident", gap=True)


def test_queue_judge_requires_the_shared_checker_cause(tmp_path):
    class Model:
        identity = {"model": "fixture"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key == "cause.starvation" else "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0001"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    score = judge_fabric(
        Model(),
        tmp_path / "judge",
        {
            "anomaly": True,
            "service_violation": True,
            "health_queue": True,
            "diagnosis": "Slow background checks prevent timely checks of reachable serving replicas.",
        },
        FabricDiagnosis(
            True, ("catalog",), "iad-s1", "routing", "A route disappeared.", ("obs-0001",)
        ),
        [
            {
                "observation_id": "obs-0001",
                "tool": "forwarding_history",
                "status": "completed",
                "result": {},
            }
        ],
        incident="Catalog requests are slow.",
        environment="Health jobs share workers.",
    ).judgment
    assert score is not None and not score.passed
    assert "cause.starvation" in score.required_checks_failed

import json
from pathlib import Path

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_replication_variants_share_tools_and_inventory():
    cases = [
        load_case(ROOT / "cases" / f"replica_partition_{variant}")
        for variant in ("control", "promotion", "read_fence", "mixed_reads")
    ]
    public = [
        (case.incident, case.environment, create_fabric_tools(create_backend(case)))
        for case in cases
    ]
    first = public[0][2]
    for incident, environment, tools in public:
        assert (incident, environment) == public[0][:2]
        assert tools.definitions() == first.definitions()
        assert tools.call("network_inventory", {}) == first.call("network_inventory", {})


def test_replication_judge_requires_the_stale_read_cause_when_present(tmp_path):
    class Model:
        identity = {"model": "fixture"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key == "cause.read" else "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0001"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    answer = FabricDiagnosis(
        True,
        ("iad-client1/commit",),
        "sjc-api",
        "writer moved",
        "Writes from IAD now go to SJC.",
        ("obs-0001",),
    )
    trace = [
        {
            "observation_id": "obs-0001",
            "tool": "request_metrics",
            "status": "completed",
            "result": {},
        }
    ]
    for stale in (True, False):
        grade = judge_fabric(
            Model(),
            tmp_path / str(stale),
            {
                "anomaly": True,
                "replication": True,
                "stale_read": stale,
                "diagnosis": "A partition moved the writer lease to SJC.",
            },
            answer,
            trace,
            incident="Writes are slow.",
            environment="Three catalog databases.",
        ).judgment
        assert grade is not None
        assert grade.passed is not stale
        assert grade.required_checks_failed == (("cause.read",) if stale else ())

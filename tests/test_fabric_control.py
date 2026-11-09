import json
from pathlib import Path

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_control_plane_variants_share_the_public_inputs():
    short, expired = [
        load_case(ROOT / "cases" / f"control_plane_{name}") for name in ("short", "expired")
    ]
    assert (short.incident, short.environment) == (expired.incident, expired.environment)
    healthy, degraded = [create_fabric_tools(create_backend(case)) for case in (short, expired)]
    assert healthy.definitions() == degraded.definitions()
    assert healthy.call("network_inventory", {}) == degraded.call("network_inventory", {})


def test_control_plane_scope_tracks_each_fallback_in_both_directions():
    case = load_case(ROOT / "cases/control_plane_expired")
    backend = create_backend(case)
    for client, replica, expected in (
        ("iad-client1", "ord-catalog", "ord"),
        ("ord-client2", "iad-catalog", "ord"),
        ("iad-client1", "sjc-catalog", None),
        ("ord-client1", "sjc-catalog", None),
    ):
        assert backend._affected_site({"client": client, "replica": replica}, ("ord",)) == expected


def test_control_plane_rubric_requires_the_shared_maintenance_cause(tmp_path):
    class Model:
        identity = {"driver": "fixture", "model": "judge-test"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key == "cause.maintenance" else "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0001"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    answer = FabricDiagnosis(
        True,
        ("iad-client1 to ord-catalog",),
        "ord-b1",
        "routing",
        "The primary path expired and overloaded the backup.",
        ("obs-0001",),
    )
    grade = judge_fabric(
        Model(),
        tmp_path / "judge",
        {"anomaly": True, "control_plane": True, "diagnosis": "Maintenance suspended both jobs."},
        answer,
        [
            {
                "observation_id": "obs-0001",
                "tool": "control_history",
                "status": "completed",
                "result": {},
            }
        ],
        incident="HTTP timeouts.",
        environment="Three sites.",
    ).judgment
    assert grade is not None
    assert not grade.passed
    assert grade.required_checks_failed == ("cause.maintenance",)


def test_control_collector_keeps_the_last_successful_snapshot():
    case = load_case(ROOT / "cases/control_plane_expired")
    backend = create_backend(case)
    row = {
        "collector_target": "ord",
        "client": "iad-client2",
        "replica": "ord-catalog",
        "status": "ok",
        "latency_ms": 10,
        "started_at": 10,
    }
    baseline = {
        "observed_at": 11,
        "processes": {"ord-b1": "running"},
        "sessions": {"ord-s1": {"peers": {"172.31.13.2": "Established"}}},
    }
    received = backend._collector_records([row], baseline)["ord"]
    stalled = {**baseline, "observed_at": 29, "processes": {"ord-b1": "stopped"}}
    missed = backend._collector_records([{**row, "latency_ms": 450, "started_at": 28}], stalled)[
        "ord"
    ]
    assert missed["result"] == "deadline_missed"
    assert missed["last_successful_record"] == received["last_successful_record"]
    assert missed["attempted_at"] > missed["last_successful_record"]["observed_at"]

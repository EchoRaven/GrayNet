import hashlib
import json

import pytest

from graynet.agents.base import FabricDiagnosis
from graynet.artifacts.records import RunArtifacts, write_json
from graynet.evaluation.fabric_judge import active_questions, judge_fabric, parse_checklist
from graynet.evaluation.models import Completion
from graynet.execution.fabric_judgment import rescore_fabric_runs

INCIDENT = "Clients report that HTTP requests time out."
CONTEXT = {"incident": INCIDENT, "environment": "Four racks and two spines."}
TRACE = [
    {
        "observation_id": "obs-0001",
        "tool": "trace_requests",
        "status": "completed",
        "arguments": {"request_ids": ["req-00001"]},
        "result": {"deadline_ms": 40, "requests": [{"id": "req-00001", "status": "timeout"}]},
    }
]
REFERENCE = {
    "anomaly": True,
    "component": "leaf3",
    "mechanism": "packet_loss",
    "diagnosis": "Requests to 10.70.3.0/24 stop at leaf3.",
    "affected_traffic": ["destination-prefix:10.70.3.0/24"],
    "service_violation": True,
}
ANSWER = FabricDiagnosis(
    True,
    ("destination-prefix:10.70.3.0/24",),
    "leaf3",
    "packet_loss",
    "The request timed out after arriving at leaf3.",
    ("obs-0001",),
)


def responses(questions, no=()):
    return {
        key: {
            "answer": "no" if key in no else "yes",
            "reason": "A short rubric justification.",
            "evidence": ["obs-0001"],
        }
        for key in questions
    }


def test_score_uses_applicable_questions_and_required_checks():
    questions = active_questions(True)
    missing_scope = ("scope.affected", "scope.comparison", "evidence.support")
    grade = parse_checklist(
        json.dumps(responses(questions, missing_scope)), TRACE, questions=questions
    )
    assert grade.score == 70 and grade.passed
    assert grade.dimension_scores["scope"] == 0
    grade = parse_checklist(
        json.dumps(responses(questions, ("location.evidence",))), TRACE, questions=questions
    )
    assert grade.score == 90 and not grade.passed
    assert grade.required_checks_failed == ("location.evidence",)

    healthy = active_questions(False)
    grade = parse_checklist(
        json.dumps(responses(healthy, ("evidence.support",))), TRACE, questions=healthy
    )
    assert grade.score == 75 and grade.passed
    assert set(grade.dimension_scores) == {"impact", "evidence"}
    grade = parse_checklist(
        json.dumps(responses(healthy, ("evidence.limits",))), TRACE, questions=healthy
    )
    assert grade.score == 75 and not grade.passed


@pytest.mark.parametrize("references", [[], ["obs-0002"], ["obs-0001", "obs-0001"]])
def test_judge_rejects_unsupported_or_invented_evidence(references):
    questions = active_questions(True)
    raw = responses(questions)
    raw["location.evidence"]["evidence"] = references
    with pytest.raises(ValueError, match="evidence|observation"):
        parse_checklist(json.dumps(raw), TRACE, questions=questions)


class Model:
    identity = {"driver": "fixture", "model": "judge-test"}

    def __init__(self):
        self.calls = []

    def complete(self, prompt, schema):
        self.calls.append((prompt, schema))
        return Completion(json.dumps(responses(schema["properties"])))


def test_fabric_judge_uses_the_existing_cited_evidence_recorder(tmp_path):
    unselected = {
        **TRACE[0],
        "observation_id": "obs-0002",
        "result": {"private": "unselected observation"},
    }
    model = Model()
    result = judge_fabric(
        model, tmp_path / "judge", REFERENCE, ANSWER, [*TRACE, unselected], **CONTEXT
    )
    assert result.status == "completed" and result.judgment.passed
    assert result.judgment.score == 100
    dossier = json.loads((tmp_path / "judge/input.json").read_text())
    assert dossier["reference"] == REFERENCE
    assert [row["observation_id"] for row in dossier["observations"]] == ["obs-0001"]
    assert "unselected observation" not in model.calls[0][0]
    assert (tmp_path / "judge/evaluation.json").is_file()


def test_signed_dns_rubric_requires_both_causes_in_a_paired_case(tmp_path):
    reference = {**REFERENCE, "dnssec_cache_faults": ["cache", "proof"]}
    model = Model()
    judge_fabric(model, tmp_path / "judge", reference, ANSWER, TRACE, **CONTEXT)
    questions = model.calls[0][1]["properties"]
    assert {"cache.cause", "proof.cause", "proof.location"} <= questions.keys()
    assert "authority.cause" not in questions


def test_saved_fabric_grading_preserves_the_run_and_uses_its_archived_scope(tmp_path):
    source = tmp_path / "original"
    artifacts = RunArtifacts.create("fabric-prefix-example", "run-case", output=source)
    write_json(artifacts.agent / "input" / "context.json", CONTEXT)
    scenario = (
        "id: fabric-prefix-example\nworkload: {kind: http_fabric}\n"
        "fault: {kind: prefix_loss, node: leaf3, prefix: 10.70.3.0/24}\n"
    )
    artifacts.finish(
        {
            "run": {
                "case_id": "fabric-prefix-example",
                "status": "valid",
                "agent_status": "completed",
                "agent_answer": vars(ANSWER),
                "fabric_evaluation": {},
            },
            "ground_truth": {
                k: v
                for k, v in REFERENCE.items()
                if k not in {"affected_traffic", "service_violation"}
            },
            "agent": {"uses_model": True},
            "evidence": {
                "phases": {"incident": {"impact": {"service_violation": True}}},
                "source_snapshot": {
                    "cases/archive/scenario.yaml": {
                        "content": scenario,
                        "sha256": hashlib.sha256(scenario.encode()).hexdigest(),
                    }
                },
            },
        },
        trace=TRACE,
    )
    before = {file: file.read_bytes() for file in source.rglob("*") if file.is_file()}
    model = Model()
    out = tmp_path / "grades"
    reports = rescore_fabric_runs([source], out, model)
    assert reports[0]["evaluation"]["judgment"]["passed"]
    dossier = json.loads((out / "01-fabric-prefix-example" / "input.json").read_text())
    assert dossier["reference"] == REFERENCE
    assert before == {file: file.read_bytes() for file in source.rglob("*") if file.is_file()}
    with pytest.raises(ValueError, match="outside the original"):
        rescore_fabric_runs([source], source / "grades", model)
    (source / "result.json").write_bytes(before[source / "result.json"] + b" ")
    with pytest.raises(ValueError, match="artifact hash"):
        rescore_fabric_runs([source], tmp_path / "tampered", model)
    assert len(model.calls) == 1

import json
from pathlib import Path

import pytest

from graynet.environments.containerlab import create_backend
from graynet.environments.faults import CompositeFault
from graynet.scenarios.definitions import load_case

EXAMS = Path(__file__).parents[1] / "exams"
SIZES = {"exam_a": 20, "exam_b": 50, "exam_c": 100}
TIER_NETWORK = {
    "small": "two_path",
    "mid": "mesh_n10",
    "large": "mesh_n20",
    "real-large": "large_mesh",
}


def _key(exam: str) -> dict:
    return json.loads((EXAMS / exam / "answer_key.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("exam", sorted(SIZES))
def test_exam_answer_key_matches_its_question_folders(exam) -> None:
    key = _key(exam)
    folders = sorted(path.name for path in (EXAMS / exam).iterdir() if path.is_dir())
    assert len(key["questions"]) == key["questions_total"] == SIZES[exam]
    assert [q["case"] for q in key["questions"]] == [f"{exam}/{name}" for name in folders]
    assert [q["question"] for q in key["questions"]] == list(range(1, SIZES[exam] + 1))
    # Ladder: tiers run small to real-large, disasters rise within each tier.
    order = list(TIER_NETWORK)
    tiers = [order.index(q["tier"]) for q in key["questions"]]
    assert tiers == sorted(tiers)
    signatures = set()
    for q in key["questions"]:
        assert q["network"] == TIER_NETWORK[q["tier"]]
        assert 1 <= len(q["disasters"]) <= 5
        locations = [d["location"] for d in q["disasters"]]
        assert len(locations) == len(set(locations))
        signature = (q["network"], frozenset((d["type"], d["location"]) for d in q["disasters"]))
        assert signature not in signatures, f"{q['id']} repeats an earlier question"
        signatures.add(signature)


@pytest.mark.parametrize("exam", sorted(SIZES))
def test_every_exam_question_builds_its_faults_and_answer_contract(exam) -> None:
    for q in _key(exam)["questions"]:
        case = load_case(EXAMS / q["case"])
        assert case.case_id == q["id"]
        backend = create_backend(case)  # Also runs the visibility/answer-contract audit.
        fault = backend.fault
        assert isinstance(fault, CompositeFault)
        assert len(fault.children) == len(q["disasters"])
        assert not any(fault.decoys)
        components = set(backend.network.policy.components)
        truth = case.ground_truth
        assert {truth.component, *truth.component_aliases} <= components
        assert truth.mechanism == ("multiple" if len(q["disasters"]) > 1 else truth.mechanism)
        if len(q["disasters"]) > 1:
            # Bursty-only questions cannot show repeatable degradation.
            assert any(d["type"] != "congestion" for d in q["disasters"])
            assert all(d["type"] != "rate_limit" for d in q["disasters"])

from pathlib import Path

import pytest

from graynet.case import CaseFormatError, load_case


FIXTURE = Path(__file__).parent / "fixtures" / "sustained_congestion"


def test_load_case() -> None:
    case = load_case(FIXTURE)
    assert case.case_id == "sustained-congestion-01"
    assert case.ground_truth.component == "r1-r2"
    assert case.validation.threshold == 0.20
    assert "slower than expected" in case.prompt


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("schema_version: 1", "schema_version: 2", "schema_version"),
        ("schema_version: 1", "schema_version: true", "schema_version"),
        ("id: sustained-congestion-01", "id: ../../outside", "lowercase slug"),
        ("anomaly: true", "anomaly: false", "healthy control"),
        ("effect: degraded", "effect: stable", "must agree"),
        ("threshold: 0.20", "threshold: 0", "positive"),
        ("min_samples: 5", "min_samples: 2", "at least 3"),
        ("topology: topology.clab.yml", "topology: missing.yml", "does not exist"),
        ("topology: topology.clab.yml", "topology: ../../outside.yml", "inside the case directory"),
    ],
)
def test_reject_inconsistent_case(tmp_path: Path, old: str, new: str, message: str) -> None:
    source = (FIXTURE / "scenario.yaml").read_text(encoding="utf-8")
    (tmp_path / "scenario.yaml").write_text(source.replace(old, new), encoding="utf-8")
    (tmp_path / "prompt.md").write_text((FIXTURE / "prompt.md").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "topology.clab.yml").touch()
    with pytest.raises(CaseFormatError, match=message):
        load_case(tmp_path)


def test_reject_unknown_fields(tmp_path: Path) -> None:
    source = (FIXTURE / "scenario.yaml").read_text(encoding="utf-8")
    (tmp_path / "scenario.yaml").write_text(source + "unknown: value\n", encoding="utf-8")
    (tmp_path / "prompt.md").write_text("Investigate.", encoding="utf-8")
    (tmp_path / "topology.clab.yml").touch()
    with pytest.raises(CaseFormatError, match="unknown scenario field"):
        load_case(tmp_path)

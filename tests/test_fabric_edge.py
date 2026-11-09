import json
from pathlib import Path

import pytest

from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_edge import (
    BURST_BIN_SECONDS,
    BURST_MEAN_MBPS,
    bgp_routes,
    byte_schedule,
)
from graynet.evaluation.fabric_diagnosis import service_impact
from graynet.evaluation.fabric_judge import active_questions
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import FabricTools

ROOT = Path(__file__).resolve().parents[1]


def test_edge_cases_share_the_public_environment_and_tools():
    cases = [load_case(path) for path in sorted((ROOT / "cases").glob("edge_*"))]
    assert len(cases) == 3
    backends = [create_backend(case) for case in cases]
    assert len({backend.environment_sha256 for backend in backends}) == 1
    tools = [FabricTools(backend) for backend in backends]
    assert tools[0].definitions() == tools[1].definitions() == tools[2].definitions()
    assert tools[0].definitions()[-1]["name"] == "queue_timeline"
    assert all(backend.integrity["passed"] for backend in backends)
    with pytest.raises(ValueError, match="measurement phase"):
        tools[0].call("queue_timeline", {"node": "spine1", "phase": "recovery", "window": 1})


def test_burst_replay_scales_mean_and_retains_quiet_and_peak_bins():
    fixture = ROOT / "environments" / "fabric_edge" / "burst_profile.json"
    source = json.loads(fixture.read_text())
    samples = source["ingress_bytes"]
    schedule = byte_schedule(samples, BURST_MEAN_MBPS, interval=BURST_BIN_SECONDS)
    assert len(schedule) == len(samples) == 64
    assert max(schedule) > 8 * sum(schedule) / len(schedule)
    assert 0 in schedule
    assert 8e-6 * sum(schedule) / (len(schedule) * BURST_BIN_SECONDS) == pytest.approx(
        BURST_MEAN_MBPS, abs=0.001
    )


def test_route_history_keeps_rejected_candidates_to_distinguish_withdrawal():
    prefix = "10.70.1.0/24"
    routes = bgp_routes(
        {
            "routes": {
                prefix: [
                    {"path": "65201 65101", "peerId": "172.30.3.2"},
                    {"path": "65202 65101", "peerId": "172.30.3.6", "bestpath": True},
                ]
            }
        }
    )
    assert [(item["as_path"], item["selected"]) for item in routes[prefix]] == [
        ("65201 65101", False),
        ("65202 65101", True),
    ]


def test_edge_impact_counts_required_windows_and_ignores_earlier_comparison():
    trace = [
        {
            "tool": "request_metrics",
            "result": {
                "phase": name,
                "allowed_miss_fraction": 0.05,
                "windows_to_violate": 3,
                "groups": {"all": [{"misses": count, "requests": 100} for count in misses]},
            },
        }
        for name, misses in (
            ("baseline", [0, 0, 0, 0, 0]),
            ("earlier", [0, 0, 0, 0, 0]),
            ("incident", [7, 1, 9, 0, 6]),
        )
    ]
    assert service_impact(trace) is True
    trace[-1]["result"]["groups"]["all"][-1]["misses"] = 1
    assert service_impact(trace) is False


def test_edge_rubric_requires_evidence_for_initiating_change():
    question = active_questions(True, causal=True)["cause.explanation"]
    assert question.required and question.needs_evidence
    assert "initiating change" in question.text
    assert question != active_questions(True)["cause.explanation"]

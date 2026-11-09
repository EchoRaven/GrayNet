import copy
import json
from pathlib import Path

from graynet.agents.base import FabricDiagnosis
from graynet.environments.containerlab import create_backend
from graynet.evaluation.fabric_judge import judge_fabric
from graynet.evaluation.models import Completion
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def health_backend():
    return create_backend(load_case(ROOT / "cases/health_exclusion"))


def phase_evidence(backend, *, gap, excluded):
    routing = {
        node: {
            "routes": {
                backend.new_service.prefix: {
                    "bgp": [{"selected": True}],
                    "kernel": []
                    if gap and node in backend.blockers
                    else [{"dst": backend.new_service.prefix}],
                }
            },
            "peer_states": {"172.31.1.1": "Established"},
        }
        for node in backend.monitors
    }
    direct = [
        {
            "client": client,
            "replica": replica,
            "path": "/work",
            "status": 200,
            "body": replica,
            "latency_ms": 125,
        }
        for client in backend.measured_clients
        for replica in backend.capacities
    ]
    direct += [
        {
            "client": client,
            "replica": backend.service,
            "path": "/health",
            "status": "error" if gap and client == backend.monitor else 200,
            "body": backend.service,
            "latency_ms": 250 if gap and client == backend.monitor else 5,
        }
        for client in backend.measured_clients
    ]
    replicas = [node for node in backend.capacities if not excluded or node != backend.service]
    rows = [
        {
            "client": client,
            "replica": replicas[index % len(replicas)],
            "body": replicas[index % len(replicas)],
            "status": 200,
            "latency_ms": 1000 if excluded and index % 2 else 300,
        }
        for client in backend.measured_clients
        for index in range(8)
    ]
    return {
        "routing": routing,
        "routing_after": copy.deepcopy(routing),
        "direct": direct,
        "captures": {
            node: [
                f"1.0 eth1 In IP {backend.hosts[backend.monitor].address}.23001 > {backend.new_service.address}.8095: Flags [S]"
            ]
            if gap
            else []
            for node in backend.blockers
        },
        "checks": [
            {
                "node": replica,
                "excluded": excluded and replica == backend.service,
                "result": {"status": "error" if gap and replica == backend.service else 200},
            }
            for replica in backend.capacities
            for _ in range(3)
        ],
        "windows": [
            {
                "requests": copy.deepcopy(rows),
                "queues": [
                    {
                        "rows": [
                            {
                                "svname": node,
                                "status": "MAINT"
                                if excluded and node == backend.service
                                else "no check",
                                "qcur": "12",
                            }
                            for node in backend.capacities
                        ]
                    }
                ],
            }
            for _ in range(3)
        ],
    }


def test_health_variants_share_the_public_contract():
    cases = [load_case(ROOT / "cases" / f"health_{name}") for name in ("control", "exclusion")]
    tools = [create_fabric_tools(create_backend(case)) for case in cases]
    assert (cases[0].incident, cases[0].environment, cases[0].workload) == (
        cases[1].incident,
        cases[1].environment,
        cases[1].workload,
    )
    assert tools[0].definitions() == tools[1].definitions()
    assert tools[0].call("network_inventory", {}) == tools[1].call("network_inventory", {})


def test_health_admission_requires_working_direct_service():
    backend = health_backend()
    backend.evidence["phases"]["incident"] = phase_evidence(backend, gap=True, excluded=True)
    assert not backend._check_phase("incident", gap=True, excluded=True)
    backend.evidence["phases"]["incident"]["direct"][0]["status"] = "error"
    assert any(
        "unexpected_direct_result" in reason
        for reason in backend._check_phase("incident", gap=True, excluded=True)
    )


def test_packet_observations_report_truncation():
    backend = health_backend()
    node = backend.blockers[0]
    address = backend.new_service.address
    backend.evidence["phases"]["incident"] = {
        "captures": {node: [f"1.0 eth1 In IP 10.83.11.2.23001 > {address}.8095: Flags [S]"] * 130}
    }
    tools = create_fabric_tools(backend)
    query = {"phase": "incident", "device": node, "address": address}
    result = tools.call("packet_headers", query)
    assert len(result["headers"]) == 120
    assert result["total_headers"] == 130 and result["truncated"] is True
    backend.evidence["phases"]["incident"]["captures"][node] = []
    result = tools.call("packet_headers", query)
    assert result["headers"] == [] and result["total_headers"] == 0
    assert result["truncated"] is False


def test_capacity_intervention_must_leave_the_check_path_broken():
    backend = health_backend()
    backend.evidence["phases"]["capacity_restored"] = phase_evidence(
        backend, gap=True, excluded=False
    )
    assert not backend._check_phase("capacity_restored", gap=True, excluded=False)
    backend.evidence["phases"]["capacity_restored"]["routing"][backend.blockers[0]]["routes"][
        backend.new_service.prefix
    ]["kernel"] = [{"dst": backend.new_service.prefix}]
    assert any(
        "unexpected_forwarding" in reason
        for reason in backend._check_phase("capacity_restored", gap=True, excluded=False)
    )


def test_health_judge_rejects_queues_without_the_cause(tmp_path):
    class Model:
        identity = {"model": "fixture"}

        def complete(self, prompt, schema):
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "no" if key == "location.path" else "yes",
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
            "health_feedback": True,
            "diagnosis": "Failed check routing removes working capacity.",
        },
        FabricDiagnosis(
            True,
            ("catalog",),
            "remaining replicas",
            "queues",
            "Requests waited for capacity.",
            ("obs-0001",),
        ),
        [
            {
                "observation_id": "obs-0001",
                "tool": "request_metrics",
                "status": "completed",
                "result": {},
            }
        ],
        incident="Catalog requests are slow.",
        environment="Three sites and an HTTP load balancer.",
    ).judgment
    assert score is not None and not score.passed
    assert score.required_checks_failed == ("location.path",)

"""Run a fabric case without a model and save the public investigation."""

from dataclasses import asdict

from graynet.agents.base import FabricDiagnosis
from graynet.agents.fabric_walkthrough import MAX_CALLS, TIMEOUT_SECONDS, FabricWalkthrough
from graynet.artifacts.records import RunArtifacts, write_json
from graynet.artifacts.trajectory import save_trajectory
from graynet.environments.fabric import FabricBackend
from graynet.environments.fabric_dns import DNS_WORKLOAD, DnsFabricBackend
from graynet.environments.fabric_dns_cache import WORKLOAD as DNS_CACHE_WORKLOAD
from graynet.environments.fabric_dns_cache import DnsCacheBackend
from graynet.environments.fabric_dnssec_cache import WORKLOAD as DNSSEC_CACHE_WORKLOAD
from graynet.environments.fabric_http_body import WORKLOAD as HTTP_BODY_WORKLOAD
from graynet.environments.fabric_http_body import HttpBodyBackend
from graynet.environments.fabric_pool import PoolFabricBackend, is_pool_case
from graynet.environments.fabric_replication import WORKLOAD as REPLICA_WORKLOAD
from graynet.environments.fabric_replication import ReplicaFabricBackend
from graynet.environments.fabric_tcp_close import WORKLOAD as TCP_CLOSE_WORKLOAD
from graynet.environments.fabric_tcp_close import TcpCloseBackend
from graynet.environments.fabric_tcp_nat import WORKLOAD as TCP_NAT_WORKLOAD
from graynet.environments.fabric_tcp_nat import TcpNatBackend
from graynet.evaluation.fabric_diagnosis import score_fabric_diagnosis, service_impact
from graynet.evaluation.integrity import audit_evidence, audit_observations
from graynet.execution.runner import CaseRun, run_case
from graynet.scenarios.definitions import CaseDefinition
from graynet.tools.fabric import create_fabric_tools


def run_fabric_walkthrough(
    case: CaseDefinition,
    backend: FabricBackend
    | PoolFabricBackend
    | DnsFabricBackend
    | DnsCacheBackend
    | ReplicaFabricBackend
    | TcpCloseBackend
    | TcpNatBackend
    | HttpBodyBackend,
    artifacts: RunArtifacts,
) -> tuple[CaseRun, dict, list[dict], dict | None]:
    """Execute and score the public investigation inside the normal case lifecycle."""
    tools = create_fabric_tools(backend)
    walkthrough = FabricWalkthrough(tools)
    context = {
        "incident": case.incident,
        "environment": case.environment,
        "tools": tools.definitions(),
    }
    write_json(artifacts.agent / "input" / "context.json", context)
    (artifacts.agent / "input" / "prompt.txt").write_text(case.incident, encoding="utf-8")
    result = run_case(case, backend, walkthrough)
    metadata = {
        "driver": "fabric-walkthrough",
        "version": "1",
        "uses_model": False,
        "status": result.agent_status,
        "max_tool_calls": MAX_CALLS,
        "timeout_seconds": TIMEOUT_SECONDS,
        "tool_definitions": [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["inputSchema"],
                },
            }
            for tool in tools.definitions()
        ],
        "visibility_audit": audit_observations(walkthrough.trace),
    }
    score = fabric_score(case, backend, result, walkthrough.trace)
    if score is not None:
        metadata["submission"] = asdict(result.agent_answer)
        write_json(artifacts.agent / "diagnosis.json", metadata["submission"])
        write_json(artifacts.evaluator / "fabric-score.json", score)
        write_json(
            artifacts.directory / "review" / "packet.json",
            {**context, "observations": walkthrough.trace},
        )
    save_trajectory(artifacts.agent, trace=walkthrough.trace, metadata=metadata)
    return result, metadata, walkthrough.trace, score


def fabric_score(
    case: CaseDefinition,
    backend: FabricBackend
    | PoolFabricBackend
    | DnsFabricBackend
    | DnsCacheBackend
    | ReplicaFabricBackend
    | TcpCloseBackend
    | TcpNatBackend
    | HttpBodyBackend,
    result: CaseRun,
    trace: list[dict],
) -> dict | None:
    """Score a valid fabric case after recovery, using only cited tool observations."""
    if result.status != "valid" or result.agent_status != "completed":
        return None
    answer = result.agent_answer
    assert isinstance(answer, FabricDiagnosis)
    expected_impact = backend.evidence["phases"]["incident"]["impact"]["service_violation"]
    if (
        is_pool_case(case)
        or case.workload.get("kind")
        in (
            DNS_WORKLOAD,
            DNS_CACHE_WORKLOAD,
            DNSSEC_CACHE_WORKLOAD,
            REPLICA_WORKLOAD,
            TCP_CLOSE_WORKLOAD,
            TCP_NAT_WORKLOAD,
            HTTP_BODY_WORKLOAD,
        )
        or backend.multisite is not None
    ):
        cited = [entry for entry in trace if entry.get("observation_id") in answer.evidence]
        return {
            "service_impact_correct": answer.detected == expected_impact,
            "cited_service_impact": service_impact(cited),
            "evidence_audit": audit_evidence(answer, trace),
        }
    truth = case.ground_truth
    return asdict(
        score_fabric_diagnosis(
            answer,
            trace,
            expected_impact=expected_impact,
            expected_scope=backend.expected_scope(),
            expected_component=truth.component,
            expected_mechanism=truth.mechanism,
        )
    )

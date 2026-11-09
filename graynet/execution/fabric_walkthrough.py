"""Run a fabric case without a model and save the public investigation."""

from dataclasses import asdict

from graynet.agents.base import FabricDiagnosis
from graynet.agents.fabric_walkthrough import MAX_CALLS, TIMEOUT_SECONDS, FabricWalkthrough
from graynet.artifacts.records import RunArtifacts, write_json
from graynet.artifacts.trajectory import save_trajectory
from graynet.environments.fabric import FabricBackend
from graynet.evaluation.fabric_diagnosis import score_fabric_diagnosis
from graynet.evaluation.integrity import audit_observations
from graynet.execution.runner import CaseRun, run_case
from graynet.scenarios.definitions import CaseDefinition
from graynet.tools.fabric import FabricTools


def run_fabric_walkthrough(
    case: CaseDefinition, backend: FabricBackend, artifacts: RunArtifacts
) -> tuple[CaseRun, dict, list[dict], dict | None]:
    """Execute and score the public investigation inside the normal case lifecycle."""
    tools = FabricTools(backend)
    walkthrough = FabricWalkthrough(tools)
    context = {
        "incident": case.incident,
        "environment": case.environment,
        "tools": tools.definitions(),
    }
    write_json(artifacts.agent / "input" / "context.json", context)
    (artifacts.agent / "input" / "prompt.txt").write_text(case.incident, encoding="utf-8")
    result = run_case(case, backend, walkthrough)
    scope = backend.expected_scope()
    truth = case.ground_truth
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
    score = None
    if result.status == "valid" and result.agent_status == "completed":
        answer = result.agent_answer
        assert isinstance(answer, FabricDiagnosis)
        score = asdict(
            score_fabric_diagnosis(
                answer,
                walkthrough.trace,
                expected_impact=backend.evidence["phases"]["incident"]["impact"][
                    "service_violation"
                ],
                expected_scope=scope,
                expected_component=truth.component,
                expected_mechanism=truth.mechanism,
            )
        )
        metadata["submission"] = asdict(answer)
        write_json(artifacts.agent / "diagnosis.json", asdict(answer))
        write_json(artifacts.evaluator / "fabric-score.json", score)
        write_json(
            artifacts.directory / "review" / "packet.json",
            {**context, "observations": walkthrough.trace},
        )
    save_trajectory(artifacts.agent, trace=walkthrough.trace, metadata=metadata)
    return result, metadata, walkthrough.trace, score

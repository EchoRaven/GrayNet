"""Run a complete fabric evaluation on the current Linux machine."""

import json
import os
import platform
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from graynet.agents.base import FabricDiagnosis
from graynet.agents.fabric_codex import FabricCodex
from graynet.artifacts.records import RunArtifacts, write_json
from graynet.artifacts.trajectory import save_trajectory
from graynet.environments.containerlab import ContainerlabBackend, create_backend
from graynet.evaluation.integrity import audit_observations
from graynet.evaluation.judge import EvaluationResult, identity_digest
from graynet.evaluation.models import JudgmentModel
from graynet.execution.fabric_judgment import fabric_evaluation_identity, judge_fabric_record
from graynet.execution.fabric_walkthrough import fabric_score
from graynet.execution.runner import CaseRun, run_case
from graynet.scenarios.definitions import CaseDefinition
from graynet.tools.broker import ToolBroker
from graynet.tools.fabric import create_fabric_tools
from graynet.tools.network import NetworkTools

FABRIC_LOCK = Path("/tmp/graynet-fabric-live.lock")


@contextmanager
def fabric_lock() -> Iterator[None]:
    """Prevent simultaneous deployments by local and optional remote runners."""
    import fcntl

    flags = os.O_RDONLY | os.O_NOFOLLOW
    created = False
    try:
        descriptor = os.open(FABRIC_LOCK, flags)
    except FileNotFoundError:
        try:
            descriptor = os.open(FABRIC_LOCK, flags | os.O_CREAT | os.O_EXCL, 0o666)
            created = True
        except FileExistsError:
            descriptor = os.open(FABRIC_LOCK, flags)
    with os.fdopen(descriptor, "rb") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError("the fabric lock must be a regular file")
        if created:
            os.fchmod(lock.fileno(), 0o666)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another fabric run is already using this machine") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class LocalInvestigator:
    """Connect the agent to bounded tools on the same machine as its network."""

    def __init__(self, tools: NetworkTools, driver: FabricCodex, endpoint: Path) -> None:
        self.tools = tools
        self.driver = driver
        self.endpoint = endpoint
        self.trace: list[dict] = []
        self.public = {
            "environment": tools.inventory,
            "tools": tools.definitions(),
        }

    def diagnose(self, incident: str) -> FabricDiagnosis:
        """Serve local MCP calls for the duration of one investigation."""
        self.public = {"incident": incident, **self.public}
        broker = ToolBroker(
            self.tools,
            max_calls=self.driver.max_calls,
            timeout_seconds=self.driver.timeout + 10,
        )
        self.trace = broker.trace
        try:
            broker.start(self.endpoint)
            return self.driver.diagnose(self.public, self.endpoint)
        finally:
            broker.close()


def fabric_record(
    case: CaseDefinition,
    backend: ContainerlabBackend,
    result: CaseRun,
    trace: list[dict],
    metadata: dict,
) -> dict:
    """Build the same result contract for both execution locations."""
    score = fabric_score(case, backend, result, trace)
    return {
        # Keep the in-memory record identical to the saved JSON contract.
        "run": {**json.loads(json.dumps(asdict(result))), "fabric_evaluation": score},
        "ground_truth": asdict(case.ground_truth),
        "agent": {
            "driver": "codex",
            "uses_model": True,
            **metadata,
            "status": result.agent_status,
            "visibility_audit": audit_observations(trace),
        },
        "evidence": backend.evidence,
    }


def finish_fabric_run(
    case: CaseDefinition,
    artifacts: RunArtifacts,
    record: dict,
    trace: list[dict],
    judge: JudgmentModel,
    context: dict,
) -> dict:
    """Save the investigation and judge it after network recovery and cleanup."""
    score = record["run"]["fabric_evaluation"]
    if score is not None:
        write_json(artifacts.evaluator / "fabric-score.json", score)
        write_json(artifacts.agent / "input" / "context.json", context)
        write_json(artifacts.agent / "diagnosis.json", record["run"]["agent_answer"])
        write_json(
            artifacts.directory / "review" / "packet.json", {**context, "observations": trace}
        )
    if (artifacts.agent / "logs" / "events.jsonl").is_file():
        save_trajectory(artifacts.agent, trace=trace, metadata=record["agent"])
    identity = fabric_evaluation_identity(judge, case)
    evaluation = EvaluationResult("semantic", "not_run", identity, identity_digest(identity))
    if score is not None:
        artifacts.stage("judgment")
        evaluation = judge_fabric_record(
            judge, artifacts.evaluator / "judge", record, context, trace
        )
    record["run"]["evaluation"] = asdict(evaluation)
    artifacts.finish(record, trace=trace)
    return record["run"]


def run_local_fabric(
    case: CaseDefinition,
    artifacts: RunArtifacts,
    *,
    judge: JudgmentModel,
    model: str | None,
    effort: str | None,
    timeout: int,
    max_calls: int,
    auth_file: Path | None = None,
) -> dict:
    """Run network, investigator, and judge together without SSH or a VM."""
    if platform.system() != "Linux" or os.geteuid() != 0:
        raise RuntimeError("local fabric execution requires root on a Linux Docker host")
    if not 1 <= timeout <= 600 or not 1 <= max_calls <= 128:
        raise ValueError("fabric runs allow 1 to 600 seconds and 1 to 128 tool calls")
    with fabric_lock(), tempfile.TemporaryDirectory(prefix="gn-", dir="/tmp") as temp:
        work = Path(temp)
        driver = FabricCodex(
            work,
            artifacts.agent,
            model=model,
            effort=effort,
            timeout=timeout,
            max_calls=max_calls,
            auth_file=auth_file,
        )
        artifacts.stage("preflight")
        driver.preflight()
        backend = create_backend(case)
        backend.reserve_agent_window(timeout)
        investigator = LocalInvestigator(create_fabric_tools(backend), driver, work / "tools.sock")
        try:
            artifacts.stage("evaluation")
            result = run_case(case, backend, investigator)
            record = fabric_record(
                case, backend, result, investigator.trace, {**driver.metadata, "execution": "local"}
            )
            return finish_fabric_run(
                case, artifacts, record, investigator.trace, judge, investigator.public
            )
        except (Exception, KeyboardInterrupt):
            write_json(artifacts.evaluator / "evidence.json", backend.evidence)
            write_json(artifacts.agent / "metadata.json", driver.metadata)
            write_json(artifacts.agent / "tools.json", investigator.trace)
            raise

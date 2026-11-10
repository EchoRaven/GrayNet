"""Run the fabric on a Linux SSH host and keep Codex authentication local."""

import argparse
import json
import os
import re
import select
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from graynet.agents.base import FabricDiagnosis
from graynet.agents.fabric_codex import FabricCodex, parse_fabric_answer
from graynet.artifacts.records import RunArtifacts, write_json
from graynet.artifacts.trajectory import save_trajectory
from graynet.environments.containerlab import create_backend
from graynet.environments.fabric_control import is_control_case
from graynet.environments.fabric_dns import DNS_WORKLOAD
from graynet.environments.fabric_dns_cache import WORKLOAD as DNS_CACHE_WORKLOAD
from graynet.environments.fabric_dnssec_cache import WORKLOAD as DNSSEC_CACHE_WORKLOAD
from graynet.environments.fabric_edge import EDGE_KINDS
from graynet.environments.fabric_health import is_health_case
from graynet.environments.fabric_health_queue import is_health_queue_case
from graynet.environments.fabric_http_body import WORKLOAD as HTTP_BODY_WORKLOAD
from graynet.environments.fabric_multisite import NETWORK as MULTISITE_NETWORK
from graynet.environments.fabric_pool import is_pool_case
from graynet.environments.fabric_programming import is_programming_case
from graynet.environments.fabric_replication import WORKLOAD as REPLICA_WORKLOAD
from graynet.environments.fabric_tcp_close import WORKLOAD as TCP_CLOSE_WORKLOAD
from graynet.environments.fabric_tcp_nat import WORKLOAD as TCP_NAT_WORKLOAD
from graynet.evaluation.fabric_judge import fabric_judge_identity
from graynet.evaluation.integrity import audit_observations
from graynet.evaluation.judge import EvaluationResult, identity_digest
from graynet.evaluation.models import JudgmentModel
from graynet.execution.fabric_judgment import judge_fabric_record
from graynet.execution.fabric_walkthrough import fabric_score
from graynet.execution.runner import run_case
from graynet.paths import REPOSITORY_ROOT
from graynet.runtime.commands import run_process
from graynet.scenarios.definitions import OPERATIONS_WORKLOAD, CaseDefinition, load_case
from graynet.tools.broker import ToolBroker, start_mcp_socket
from graynet.tools.fabric import create_fabric_tools
from graynet.tools.network import NetworkTools
from graynet.tools.stdio import MAX_MESSAGE

SSH_OPTIONS = (
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForwardX11=no",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "ConnectTimeout=8",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=3",
)
MAX_CONTROL_FRAME = MAX_MESSAGE + 4096
MAX_RESULT_FRAME = 64 * 1024 * 1024
STARTUP_SECONDS = 360
CLEANUP_SECONDS = 180


class FrameReader:
    """Read bounded newline-delimited JSON from a subprocess pipe."""

    def __init__(self, pipe: BinaryIO) -> None:
        self.fd = pipe.fileno()
        self.pending = bytearray()

    def receive(self, timeout: float, maximum: int = MAX_CONTROL_FRAME) -> dict:
        deadline = time.monotonic() + timeout
        while (end := self.pending.find(b"\n")) == -1:
            if len(self.pending) > maximum:
                raise ValueError("fabric SSH frame exceeds the size limit")
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.fd], [], [], remaining)[0]:
                raise TimeoutError("timed out waiting for the fabric SSH peer")
            chunk = os.read(self.fd, 65536)
            if not chunk:
                raise EOFError("the fabric SSH peer closed the connection")
            self.pending.extend(chunk)
        if end > maximum:
            raise ValueError("fabric SSH frame exceeds the size limit")
        raw = self.pending[:end]
        del self.pending[: end + 1]
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("expected a fabric SSH JSON object")
        return value


def send_frame(pipe: BinaryIO, value: dict) -> None:
    """Send one complete SSH control frame."""
    pipe.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")
    pipe.flush()


class SSHInvestigator:
    """Give the controller public observations while the lab owns the case."""

    def __init__(self, tools: NetworkTools, timeout: int, max_calls: int) -> None:
        self.tools = tools
        self.timeout = timeout
        self.max_calls = max_calls
        self.trace: list[dict] = []
        self.metadata: dict = {}
        self.public: dict = {}

    def diagnose(self, incident: str) -> FabricDiagnosis:
        """Serve the live MCP tools until the controller submits a diagnosis."""
        broker = ToolBroker(self.tools, max_calls=self.max_calls, timeout_seconds=self.timeout + 10)
        self.trace = broker.trace
        self.public = {
            "incident": incident,
            "environment": self.tools.inventory,
            "tools": self.tools.definitions(),
        }
        send_frame(sys.stdout.buffer, {"type": "ready", "public": self.public})
        reader = FrameReader(sys.stdin.buffer)
        deadline = time.monotonic() + self.timeout + 45
        while True:
            request = reader.receive(deadline - time.monotonic())
            if request.get("type") == "mcp":
                reply = broker.dispatch(request.get("message"))
                send_frame(sys.stdout.buffer, {"type": "mcp", "message": reply})
                continue
            if request.get("type") != "submission":
                raise ValueError("unexpected fabric controller message")
            self.metadata = request["metadata"]
            if error := request.get("error"):
                raise RuntimeError(error)
            return parse_fabric_answer(request.get("answer"))


def serve(
    directory: Path,
    revision: str,
    hostname: str,
    timeout: int,
    max_calls: int,
    output_root: Path | None = None,
) -> None:
    """Own deployment, admission, diagnosis scoring, and recovery on the lab."""
    actual = run_process(["hostname", "-f"], timeout=5).stdout.strip()
    head = run_process(["git", "rev-parse", "HEAD"], timeout=5).stdout.strip()
    dirty = run_process(["git", "status", "--porcelain"], timeout=5).stdout
    if actual != hostname or head != revision or dirty:
        raise ValueError("the lab hostname or clean checkout does not match the controller")
    case = load_case(directory)
    if not case.is_fabric:
        raise ValueError("the SSH worker requires a fabric case")
    artifacts = RunArtifacts.create(
        case.case_id,
        "run-case",
        root=output_root or REPOSITORY_ROOT.parent / "graynet-runs" / "live-fabric",
        requested={"lab_hostname": actual, "lab_revision": head},
    )
    backend = create_backend(case)
    backend.reserve_agent_window(timeout)
    investigator = SSHInvestigator(create_fabric_tools(backend), timeout, max_calls)
    try:
        artifacts.stage("evaluation")
        result = run_case(case, backend, investigator)
        score = fabric_score(case, backend, result, investigator.trace)
        record = {
            "run": {
                **asdict(result),
                "evaluation": {
                    "mode": "fabric_diagnosis",
                    "status": "completed" if score is not None else "not_run",
                },
                "fabric_evaluation": score,
            },
            "ground_truth": asdict(case.ground_truth),
            "agent": {
                "driver": "codex",
                "uses_model": True,
                **investigator.metadata,
                "status": result.agent_status,
                "lab_hostname": actual,
                "lab_revision": head,
                "visibility_audit": audit_observations(investigator.trace),
            },
            "evidence": backend.evidence,
        }
        if score is not None:
            write_json(artifacts.evaluator / "fabric-score.json", score)
            write_json(artifacts.agent / "diagnosis.json", asdict(result.agent_answer))
            write_json(
                artifacts.directory / "review" / "packet.json",
                {**investigator.public, "observations": investigator.trace},
            )
        artifacts.finish(record, trace=investigator.trace)
    except (Exception, KeyboardInterrupt) as exc:
        artifacts.fail(exc)
        raise
    send_frame(
        sys.stdout.buffer,
        {
            "type": "result",
            "record": record,
            "trace": investigator.trace,
            "remote_artifacts": str(artifacts.directory),
        },
    )


def ssh_command(
    host: str,
    checkout: Path,
    hostname: str,
    directory: Path,
    revision: str,
    timeout: int,
    max_calls: int,
    *,
    lab_python: str = ".venv/bin/python",
    output_root: Path | None = None,
) -> list[str]:
    """Build a strict SSH command without agent forwarding or local auth state."""
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", host) is None:
        raise ValueError("--lab-ssh must be an SSH host name or alias")
    if not checkout.is_absolute():
        raise ValueError("--lab-checkout must be an absolute path")
    if not lab_python.strip() or lab_python.startswith("-"):
        raise ValueError("--lab-python must be an executable name or path")
    if output_root is not None and not output_root.is_absolute():
        raise ValueError("--lab-output-root must be an absolute path")
    worker = shlex.join(
        [
            "flock",
            "-n",
            "/tmp/graynet-fabric-live.lock",
            "sudo",
            "-n",
            "--",
            lab_python,
            "-m",
            "graynet.execution.fabric_ssh",
            str(directory),
            revision,
            hostname,
            str(timeout),
            str(max_calls),
            *(["--output-root", str(output_root)] if output_root is not None else []),
        ]
    )
    return ["ssh", *SSH_OPTIONS, host, f"cd {shlex.quote(str(checkout))} && exec {worker}"]


def run_live_fabric(
    case: CaseDefinition,
    artifacts: RunArtifacts,
    *,
    judge: JudgmentModel,
    host: str,
    checkout: Path,
    hostname: str,
    model: str | None,
    effort: str | None,
    timeout: int,
    max_calls: int,
    auth_file: Path | None = None,
    lab_python: str = ".venv/bin/python",
    output_root: Path | None = None,
) -> dict:
    """Run Codex locally with an MCP bridge to the live fabric on the lab."""
    if not 1 <= timeout <= 600 or not 1 <= max_calls <= 128:
        raise ValueError("fabric runs allow 1 to 600 seconds and 1 to 128 tool calls")
    revision = run_process(["git", "-C", str(REPOSITORY_ROOT), "rev-parse", "HEAD"]).stdout.strip()
    if run_process(["git", "-C", str(REPOSITORY_ROOT), "status", "--porcelain"]).stdout:
        raise ValueError("commit the reviewed source before running the remote fabric")
    command = ssh_command(
        host,
        checkout,
        hostname,
        case.directory.relative_to(REPOSITORY_ROOT),
        revision,
        timeout,
        max_calls,
        lab_python=lab_python,
        output_root=output_root,
    )
    ssh_env = {
        key: os.environ[key]
        for key in ("HOME", "USER", "LOGNAME", "PATH", "LANG", "SSH_AUTH_SOCK")
        if key in os.environ
    }
    with tempfile.TemporaryDirectory(prefix="gn-", dir="/tmp") as temp:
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
        artifacts.stage("evaluation")
        with (
            (artifacts.evaluator / "ssh-stderr.txt").open("wb") as stderr,
            subprocess.Popen(
                command,
                env=ssh_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
            ) as process,
        ):
            assert process.stdin is not None and process.stdout is not None
            reader = FrameReader(process.stdout)
            try:
                frame = reader.receive(STARTUP_SECONDS, MAX_RESULT_FRAME)
                if frame.get("type") == "ready":
                    endpoint = work / "tools.sock"
                    lock = threading.Lock()

                    def relay(message: dict) -> dict | None:
                        with lock:
                            send_frame(process.stdin, {"type": "mcp", "message": message})
                            reply = reader.receive(30)
                        if reply.get("type") != "mcp":
                            raise ValueError("unexpected response from the fabric broker")
                        return reply["message"]

                    server, thread = start_mcp_socket(endpoint, relay)
                    answer = error = None
                    try:
                        answer = driver.diagnose(frame["public"], endpoint)
                    except (OSError, ValueError, RuntimeError) as exc:
                        error = f"{type(exc).__name__}: {exc}"
                    finally:
                        server.shutdown()
                        server.server_close()
                        thread.join(timeout=5)
                    send_frame(
                        process.stdin,
                        {
                            "type": "submission",
                            "answer": asdict(answer) if answer else None,
                            "error": error,
                            "metadata": driver.metadata,
                        },
                    )
                    frame = reader.receive(CLEANUP_SECONDS, MAX_RESULT_FRAME)
                if frame.get("type") != "result":
                    raise ValueError("expected final evidence from the fabric lab")
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=CLEANUP_SECONDS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.returncode != 0:
                raise RuntimeError("the fabric SSH worker exited unsuccessfully")

    record, trace = frame["record"], frame["trace"]
    record["agent"]["remote_artifacts"] = frame["remote_artifacts"]
    score = record["run"]["fabric_evaluation"]
    if score is not None:
        write_json(artifacts.evaluator / "fabric-score.json", score)
        context = json.loads(
            (artifacts.agent / "input" / "context.json").read_text(encoding="utf-8")
        )
        write_json(
            artifacts.directory / "review" / "packet.json", {**context, "observations": trace}
        )
    if (artifacts.agent / "logs" / "events.jsonl").is_file():
        save_trajectory(artifacts.agent, trace=trace, metadata=record["agent"])
    if score is None:
        identity = fabric_judge_identity(
            judge,
            causal=case.fault["kind"] in EDGE_KINDS,
            multisite=case.network == MULTISITE_NETWORK
            and not is_pool_case(case)
            and not is_control_case(case)
            and not is_programming_case(case)
            and not is_health_case(case)
            and not is_health_queue_case(case)
            and case.workload.get("kind")
            not in (
                DNS_WORKLOAD,
                DNS_CACHE_WORKLOAD,
                DNSSEC_CACHE_WORKLOAD,
                REPLICA_WORKLOAD,
                TCP_CLOSE_WORKLOAD,
                TCP_NAT_WORKLOAD,
                HTTP_BODY_WORKLOAD,
                OPERATIONS_WORKLOAD,
            ),
            pool=is_pool_case(case),
            dns=case.workload.get("kind") == DNS_WORKLOAD,
            control=is_control_case(case),
            replication=case.workload.get("kind") == REPLICA_WORKLOAD,
            programming=is_programming_case(case),
            dns_cache=case.workload.get("kind") == DNS_CACHE_WORKLOAD,
            dnssec_cache=case.workload.get("kind") == DNSSEC_CACHE_WORKLOAD,
            tcp_close=case.workload.get("kind") == TCP_CLOSE_WORKLOAD,
            tcp_nat=case.workload.get("kind") == TCP_NAT_WORKLOAD,
            http_body=case.workload.get("kind") == HTTP_BODY_WORKLOAD,
            health=is_health_case(case),
            health_queue=is_health_queue_case(case),
            operations=case.workload.get("kind") == OPERATIONS_WORKLOAD,
        )
        evaluation = EvaluationResult("semantic", "not_run", identity, identity_digest(identity))
    else:
        artifacts.stage("judgment")
        evaluation = judge_fabric_record(
            judge, artifacts.evaluator / "judge", record, context, trace
        )
    record["run"]["evaluation"] = asdict(evaluation)
    artifacts.finish(record, trace=trace)
    return record["run"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("revision")
    parser.add_argument("hostname")
    parser.add_argument("timeout", type=int)
    parser.add_argument("max_calls", type=int)
    parser.add_argument("--output-root", type=Path)
    args = parser.parse_args()
    serve(
        args.directory,
        args.revision,
        args.hostname,
        args.timeout,
        args.max_calls,
        args.output_root,
    )

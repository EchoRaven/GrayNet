"""Optional remote fabric adapter that keeps agent authentication on the controller."""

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
from graynet.environments.containerlab import create_backend
from graynet.evaluation.models import JudgmentModel
from graynet.execution.fabric import FABRIC_LOCK, fabric_record, finish_fabric_run
from graynet.execution.runner import run_case
from graynet.paths import REPOSITORY_ROOT
from graynet.runtime.commands import run_process
from graynet.scenarios.definitions import CaseDefinition, load_case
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
        record = fabric_record(
            case,
            backend,
            result,
            investigator.trace,
            {
                **investigator.metadata,
                "execution": "ssh",
                "lab_hostname": actual,
                "lab_revision": head,
            },
        )
        score = record["run"]["fabric_evaluation"]
        record["run"]["evaluation"] = {
            "mode": "fabric_diagnosis",
            "status": "completed" if score is not None else "not_run",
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
            str(FABRIC_LOCK),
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
    context_file = artifacts.agent / "input" / "context.json"
    context = json.loads(context_file.read_text(encoding="utf-8")) if context_file.exists() else {}
    return finish_fabric_run(case, artifacts, record, trace, judge, context)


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

"""Run the locally authenticated Codex CLI against a fabric MCP endpoint."""

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from graynet.agents.base import FabricDiagnosis, validate_fabric_submission
from graynet.artifacts.records import write_json
from graynet.runtime.codex import CodexRuntimeError, parse_events
from graynet.tools import stdio

ANSWER_FIELDS = (
    "detected",
    "affected_traffic",
    "component",
    "mechanism",
    "explanation",
    "evidence",
)
DISABLED_FEATURES = (
    "shell_tool",
    "shell_snapshot",
    "view_image",
    "apps",
    "plugins",
    "hooks",
    "browser_use",
    "computer_use",
    "multi_agent",
    "multi_agent_v2",
    "memories",
    "js_repl",
    "image_generation",
    "daemon_auto_start",
)


def fabric_answer_schema(max_calls: int) -> dict:
    """Describe the structured fabric answer and require bare observation IDs."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(ANSWER_FIELDS),
        "properties": {
            "detected": {"type": ["boolean", "null"]},
            "affected_traffic": {"type": ["array", "null"], "items": {"type": "string"}},
            "component": {"type": ["string", "null"]},
            "mechanism": {"type": ["string", "null"]},
            "explanation": {"type": "string"},
            "evidence": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": [f"obs-{i:04d}" for i in range(1, max_calls + 1)],
                },
            },
        },
    }


def parse_fabric_answer(value: object) -> FabricDiagnosis:
    """Validate the same answer contract on both sides of the SSH connection."""
    if not isinstance(value, dict) or set(value) != set(ANSWER_FIELDS):
        raise ValueError("expected a structured fabric diagnosis")
    scope, citations = value["affected_traffic"], value["evidence"]
    if (scope is not None and not isinstance(scope, list)) or not isinstance(citations, list):
        raise ValueError("traffic scope and evidence must be arrays")
    answer = FabricDiagnosis(
        value["detected"],
        tuple(scope) if scope is not None else None,
        value["component"],
        value["mechanism"],
        value["explanation"],
        tuple(citations),
    )
    validate_fabric_submission(answer)
    if any(re.fullmatch(r"obs-[0-9]{4,}", item) is None for item in answer.evidence):
        raise ValueError("evidence must contain bare observation IDs")
    return answer


class FabricCodex:
    """Use the evaluation account locally and send only MCP calls to the lab."""

    def __init__(
        self,
        work: Path,
        artifacts: Path,
        *,
        model: str | None,
        effort: str | None,
        timeout: int,
        max_calls: int,
    ) -> None:
        self.work = work
        self.artifacts = artifacts
        self.timeout = timeout
        self.max_calls = max_calls
        self.model = model
        self.effort = effort
        self.metadata = {
            "driver": "codex",
            "uses_model": True,
            "model": model,
            "reasoning_effort": effort,
            "timeout_seconds": timeout,
            "max_tool_calls": max_calls,
            "status": "not_run",
        }
        self.executable = shutil.which("codex")
        self.env: dict[str, str] = {}

    def preflight(self) -> None:
        """Fail closed before deploying a lab if the evaluation login is unavailable."""
        if self.executable is None:
            raise CodexRuntimeError("the local Codex CLI is unavailable")
        account = Path.home() / ".codex-eval"
        auth = account / "auth.json"
        try:
            if account.is_symlink() or auth.is_symlink():
                raise ValueError("the authentication file is a symlink")
            record = json.loads(auth.read_text(encoding="utf-8"))
            if (
                not isinstance(record, dict)
                or record.get("auth_mode") != "chatgpt"
                or record.get("OPENAI_API_KEY")
                or not isinstance(record.get("tokens"), dict)
                or not record["tokens"].get("access_token")
            ):
                raise ValueError("expected an OAuth login")
        except (OSError, ValueError) as exc:
            raise CodexRuntimeError("the local Codex evaluation login is unavailable") from exc

        binary_dir = self.work / "bin"
        binary_dir.mkdir()
        if host := shutil.which("codex-code-mode-host"):
            (binary_dir / "codex-code-mode-host").symlink_to(Path(host).resolve(strict=True))
        self.env = {
            "HOME": str(self.work),
            "CODEX_HOME": str(account),
            "PATH": f"{binary_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
            "TMPDIR": str(self.work),
        }
        status = subprocess.run(
            [
                self.executable,
                "-c",
                'forced_login_method="chatgpt"',
                "-c",
                'cli_auth_credentials_store="file"',
                "login",
                "status",
            ],
            cwd=self.work,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        if status.returncode != 0 or "Logged in using ChatGPT" not in status.stdout + status.stderr:
            raise CodexRuntimeError("the local Codex evaluation login is unavailable")
        version = subprocess.run(
            [self.executable, "--version"],
            cwd=self.work,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        self.metadata["codex_version"] = version.stdout.strip()

    def diagnose(self, public: dict, endpoint: Path) -> FabricDiagnosis:
        """Investigate a running fabric and capture the actual Codex tool events."""
        assert self.executable is not None and self.env
        inputs, logs = self.artifacts / "input", self.artifacts / "logs"
        inputs.mkdir(parents=True)
        logs.mkdir()
        write_json(inputs / "context.json", public)
        schema = inputs / "diagnosis.schema.json"
        write_json(schema, fabric_answer_schema(self.max_calls))
        prompt = f"""{public["incident"].strip()}

{public["environment"].strip()}

You are investigating a live lab using the network MCP tools. Compare baseline and incident request
metrics. Inspect affected and healthy request traces and router state. Use at least one fresh
http_probe to test your interpretation. Choose the client and replica based on the evidence.

Return a structured diagnosis. Set detected to whether the measured service requirement was
violated. Express affected_traffic with one or more predicates that apply together. Use
service:<name>, forward-via:<router>, replica:<host>, destination-prefix:<CIDR>, or
return-via:<router>:<interface> as appropriate. Cite the route table for an exact prefix.
Use a router, replica, or router:interface for component. Use packet_loss, delay, or congestion
where supported. Use null for any conclusion that is uncertain or does not apply.

Put your reasoning in explanation. The evidence array contains only distinct bare IDs
such as ["obs-0002", "obs-0003"]. Cite successful observations that support your claims.
You have {self.timeout} seconds and {self.max_calls} network tool calls.
"""
        (inputs / "prompt.txt").write_text(prompt, encoding="utf-8")
        config = {
            "forced_login_method": "chatgpt",
            "cli_auth_credentials_store": "file",
            "web_search": "disabled",
            "project_doc_max_bytes": 0,
            "mcp_servers.network.command": "/usr/bin/env",
            "mcp_servers.network.args": [
                "-i",
                sys.executable,
                "-I",
                str(Path(stdio.__file__).resolve()),
                str(endpoint),
            ],
            "mcp_servers.network.required": True,
            "mcp_servers.network.tool_timeout_sec": 35,
            "mcp_servers.network.default_tools_approval_mode": "approve",
            "mcp_servers.network.enabled_tools": [tool["name"] for tool in public["tools"]],
        }
        if self.effort is not None:
            config["model_reasoning_effort"] = self.effort
        command = [
            self.executable,
            "--ask-for-approval",
            "never",
            "exec",
            "--json",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--color",
            "never",
            "--output-schema",
            str(schema),
            "--output-last-message",
            str(self.artifacts / "diagnosis.json"),
        ]
        if self.model is not None:
            command.extend(["--model", self.model])
        for key, value in config.items():
            command.extend(["-c", f"{key}={json.dumps(value)}"])
        for flag in DISABLED_FEATURES:
            command.extend(["--disable", flag])
        self.metadata["tool_definitions"] = [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["inputSchema"],
                },
            }
            for tool in public["tools"]
        ]
        self.metadata["status"] = "error"
        started = time.monotonic()
        try:
            with (
                (logs / "events.jsonl").open("w") as events,
                (logs / "codex-stderr.txt").open("w") as stderr,
            ):
                process = subprocess.run(
                    [*command, "-"],
                    cwd=self.work,
                    env=self.env,
                    input=prompt,
                    text=True,
                    stdout=events,
                    stderr=stderr,
                    timeout=self.timeout,
                    check=False,
                )
        except subprocess.TimeoutExpired as exc:
            self.metadata["status"] = "timeout"
            raise CodexRuntimeError("the Codex investigation timed out") from exc
        finally:
            self.metadata["duration_seconds"] = time.monotonic() - started

        events, usage = parse_events((logs / "events.jsonl").read_text(encoding="utf-8"))
        self.metadata["usage"] = usage
        calls = [
            event["item"]
            for event in events
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("type") == "mcp_tool_call"
        ]
        self.metadata["tool_calls"] = len(calls)
        allowed = {tool["name"] for tool in public["tools"]}
        if any(
            call.get("server") != "network" or call.get("tool") not in allowed for call in calls
        ):
            raise CodexRuntimeError("the agent called a tool outside the fabric interface")
        if any(
            event.get("item", {}).get("type") in {"command_execution", "web_search", "file_change"}
            for event in events
        ):
            raise CodexRuntimeError("the agent used an operation outside the fabric interface")
        if (
            process.returncode
            or not any(call.get("status") == "completed" for call in calls)
            or not usage.get("output_tokens")
        ):
            raise CodexRuntimeError("Codex did not complete a live MCP investigation")
        answer = parse_fabric_answer(
            json.loads((self.artifacts / "diagnosis.json").read_text(encoding="utf-8"))
        )
        self.metadata["status"] = "completed"
        return answer

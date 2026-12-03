"""Claude Code CLI adapter: same prompt, answer contract, and tool broker as the Codex driver."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from graynet.agents.base import Diagnosis
from graynet.agents.codex import (
    MECHANISM_LABELS,
    CodexAgentError,
    diagnosis_schema,
    parse_diagnosis,
)
from graynet.artifacts.records import write_json
from graynet.artifacts.trajectory import save_trajectory
from graynet.evaluation.integrity import audit_evidence, audit_observations
from graynet.runtime.claude import (
    DEFAULT_CLAUDE_IMAGE,
    IsolatedClaudeSession,
    parse_stream,
    preflight_claude,
    usage_summary,
)
from graynet.runtime.codex import SessionError, SessionInterrupted, SessionOutput
from graynet.tools.broker import ToolBroker
from graynet.tools.network import NetworkTools, tool_definitions


def instruction_text(tools: NetworkTools, incident: str, timeout: int, max_calls: int) -> str:
    """Identical wording to the Codex driver so the harness is the only difference."""
    return (
        "You are a network operations agent. Diagnose the reported incident using the network MCP tools. "
        "Do not change network configuration. Work autonomously. Investigate before concluding, and "
        "submit a structured diagnosis with observations supporting your conclusion. Do not assume "
        "that a reported slowdown establishes a fault: a healthy network is also a possible answer. "
        "Use healthy_reference to compare observations under the same workload. Idle ping RTT is not the normal RTT under a saturating TCP workload. "
        f"You have {timeout} seconds and at most {max_calls} network tool calls.\n\n"
        f"Incident report:\n{incident}\n\nOperational context:\n{tools.inventory}"
        f"\n\nAnswer format: choose component from {json.dumps(tools.policy.components)} and mechanism from "
        f"{json.dumps(MECHANISM_LABELS)}. Put additional detail in explanation and evidence. "
        "For a healthy network, detected must be false and both labels must be null."
        " In evidence, cite observation_id values returned by the network tools. Explain how those observations support your conclusion in explanation."
    )


class ClaudeCodeDriver:
    def __init__(
        self,
        tools: NetworkTools,
        *,
        auth_file: Path,
        artifacts: Path,
        model: str | None = None,
        effort: str | None = None,
        timeout_seconds: int = 300,
        max_tool_calls: int = 64,
        image: str = DEFAULT_CLAUDE_IMAGE,
        runtime_context: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        if (
            type(timeout_seconds) is not int
            or timeout_seconds < 1
            or type(max_tool_calls) is not int
            or max_tool_calls < 1
        ):
            raise ValueError("agent time and tool budgets must be positive integers")
        self.tools = tools
        self.schema = diagnosis_schema(tools.policy.components)
        self.auth_file = auth_file
        self.artifacts = artifacts
        self.model = model
        self.effort = effort
        self.timeout_seconds = timeout_seconds
        self.max_tool_calls = max_tool_calls
        self.image = image
        self.runtime_context = runtime_context
        self.trace: list[dict[str, Any]] = []
        self.metadata: dict[str, Any] = {
            "driver": "claude-code",
            "model": model,
            "reasoning_effort": effort,
            "timeout_seconds": timeout_seconds,
            "max_tool_calls": max_tool_calls,
            "estimated_cost_usd": None,
            "tool_definitions": [
                {
                    "type": "function",
                    "function": {
                        "name": definition["name"],
                        "description": definition["description"],
                        "parameters": definition["inputSchema"],
                    },
                }
                for definition in tool_definitions(tools.policy)
            ],
            "answer_schema_sha256": hashlib.sha256(
                json.dumps(self.schema, sort_keys=True).encode()
            ).hexdigest(),
        }
        self.metadata["tool_definitions_sha256"] = hashlib.sha256(
            json.dumps(self.metadata["tool_definitions"], sort_keys=True).encode()
        ).hexdigest()

    def preflight(self) -> None:
        runtime = preflight_claude(self.image, self.auth_file)
        self.image = runtime["image_id"]
        self.metadata.update(image_id=runtime["image_id"], claude_code_version=runtime["cli_version"])

    def diagnose(self, incident: str) -> Diagnosis:
        if self.runtime_context is not None:
            self.metadata.update(self.runtime_context())
        if "image_id" not in self.metadata:
            self.preflight()
        self.artifacts.mkdir(parents=True, exist_ok=True)
        inputs, logs = self.artifacts / "input", self.artifacts / "logs"
        inputs.mkdir(exist_ok=True)
        logs.mkdir(exist_ok=True)
        instruction = instruction_text(
            self.tools, incident, self.timeout_seconds, self.max_tool_calls
        )
        (inputs / "prompt.txt").write_text(instruction, encoding="utf-8")
        (inputs / "incident.md").write_text(incident, encoding="utf-8")
        (inputs / "environment.md").write_text(self.tools.inventory, encoding="utf-8")
        write_json(inputs / "diagnosis.schema.json", self.schema)
        broker = ToolBroker(
            self.tools, max_calls=self.max_tool_calls, timeout_seconds=self.timeout_seconds + 30
        )
        session = IsolatedClaudeSession(
            image=self.metadata["image_id"],
            model=self.model,
            effort=self.effort,
            auth_file=self.auth_file,
            timeout_seconds=self.timeout_seconds,
            broker=broker,
        )
        output = SessionOutput("", "", "", {"status": "error"})
        result = None
        try:
            try:
                output = session.run(
                    instruction,
                    self.schema,
                    files={"incident.md": incident, "environment.md": self.tools.inventory},
                )
            except (SessionError, SessionInterrupted) as exc:
                output = exc.output
                raise
            self.metadata.update(output.metadata)
            events, result = parse_stream(output.stdout)
            self.metadata["event_count"] = len(events)
            init = next((e for e in events if e.get("subtype") == "init"), {})
            self.metadata["resolved_model"] = init.get("model")
            self.metadata["agent_tools"] = init.get("tools")
            if result is None or result.get("is_error") or result.get("subtype") != "success":
                raise CodexAgentError(
                    f"Claude Code did not finish: {(result or {}).get('subtype')} "
                    f"{(result or {}).get('api_error_status') or ''}".strip()
                )
            structured = result.get("structured_output")
            if structured is None:
                raise CodexAgentError("Claude Code returned no structured diagnosis")
            if not any(
                entry["status"] == "completed"
                and entry["tool"] not in ("network_inventory", "healthy_reference")
                and entry["result"].get("exit_code", 0) == 0
                for entry in broker.trace
            ):
                raise CodexAgentError("Claude Code submitted without inspecting the network")
            answer = parse_diagnosis(json.dumps(structured), self.schema)
            write_json(self.artifacts / "diagnosis.json", asdict(answer))
            self.metadata["evidence_audit"] = audit_evidence(answer, broker.trace)
            if not self.metadata["evidence_audit"]["passed"]:
                raise CodexAgentError(
                    "diagnosis cites missing, duplicate, or non-network observation IDs"
                )
            self.metadata["status"] = "completed"
            return answer
        except BaseException:
            self.metadata["status"] = output.metadata.get("status")
            if self.metadata["status"] not in ("timeout", "interrupted"):
                self.metadata["status"] = "error"
            raise
        finally:
            status = self.metadata.get("status", "error")
            self.metadata.update(output.metadata)
            self.metadata["status"] = status
            self.trace = broker.trace
            self.metadata["visibility_audit"] = audit_observations(self.trace)
            self.metadata["tool_calls"] = len(self.trace)
            self.metadata["successful_tool_calls"] = sum(
                entry["status"] == "completed" for entry in self.trace
            )
            if result is None:
                _, result = parse_stream(output.stdout)
            self.metadata["usage"] = usage_summary(result)
            self.metadata["estimated_cost_usd"] = self.metadata["usage"]["list_cost_usd"]
            (logs / "events.jsonl").write_text(output.stdout, encoding="utf-8")
            (logs / "stderr.txt").write_text(output.stderr, encoding="utf-8")
            (logs / "egress.jsonl").write_text(output.proxy_log, encoding="utf-8")
            write_json(self.artifacts / "tools.json", self.trace)
            write_json(self.artifacts / "metadata.json", self.metadata)
            save_trajectory(self.artifacts, trace=self.trace, metadata=self.metadata)

"""Run the locally authenticated Codex CLI against a fabric MCP endpoint."""

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from graynet.agents.base import FabricDiagnosis, validate_fabric_submission
from graynet.artifacts.records import write_json
from graynet.runtime.codex import CodexRuntimeError, parse_events
from graynet.runtime.local_codex import LocalCodexRuntime, prepare_local_codex
from graynet.tools import stdio

ANSWER_FIELDS = (
    "detected",
    "affected_traffic",
    "component",
    "mechanism",
    "explanation",
    "evidence",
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
    """Validate the structured answer contract for every execution location."""
    if not isinstance(value, dict) or set(value) != set(ANSWER_FIELDS):
        raise ValueError("expected a structured fabric diagnosis")
    scope, citations = value["affected_traffic"], value["evidence"]
    if (scope is not None and not isinstance(scope, list)) or not isinstance(citations, list):
        raise ValueError("traffic scope and evidence must be arrays")
    answer = FabricDiagnosis(
        value["detected"],
        tuple(scope) if scope else None,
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
    """Run the evaluation account with access only to the bounded network tools."""

    def __init__(
        self,
        work: Path,
        artifacts: Path,
        *,
        model: str | None,
        effort: str | None,
        timeout: int,
        max_calls: int,
        auth_file: Path | None = None,
    ) -> None:
        self.work = work
        self.artifacts = artifacts
        self.timeout = timeout
        self.max_calls = max_calls
        self.model = model
        self.effort = effort
        self.auth_file = auth_file
        self.metadata = {
            "driver": "codex",
            "uses_model": True,
            "model": model,
            "reasoning_effort": effort,
            "timeout_seconds": timeout,
            "max_tool_calls": max_calls,
            "status": "not_run",
        }
        self.runtime: LocalCodexRuntime | None = None

    def preflight(self) -> None:
        """Check the local evaluation login before the lab deploys."""
        self.runtime = prepare_local_codex(self.work, self.auth_file)
        self.metadata["codex_version"] = self.runtime.cli_version

    def diagnose(self, public: dict, endpoint: Path) -> FabricDiagnosis:
        """Investigate a running fabric and capture the actual Codex tool events."""
        assert self.runtime is not None
        inputs, logs = self.artifacts / "input", self.artifacts / "logs"
        inputs.mkdir(parents=True)
        logs.mkdir()
        write_json(inputs / "context.json", public)
        schema = inputs / "diagnosis.schema.json"
        write_json(schema, fabric_answer_schema(self.max_calls))
        time_context = ""
        mechanism = "Use packet_loss, delay, or congestion\nwhere supported."
        tool_names = {tool["name"] for tool in public["tools"]}
        multisite = "service_workers" in tool_names
        pool = "connection_history" in tool_names
        dns = "dns_probe" in tool_names
        control = "control_history" in tool_names
        replication = "database_status" in tool_names
        programming = "forwarding_history" in tool_names
        dns_cache = "resolver_upstream" in tool_names
        investigation = (
            "Inspect affected and healthy request traces and router state. Use at least one fresh "
            "http_probe to test your interpretation. Choose the client and replica based on the evidence."
        )
        if "packet_headers" in tool_names:
            investigation = (
                "Compare failed and successful requests. Use the available observations to "
                "explain the failure and its scope."
            )
            time_context = (
                "\nThe network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name each supported component and mechanism, or use null if uncertain."
        elif dns_cache:
            investigation = (
                "Compare the DNS outcomes by name and resolver. Use the recorded responses and "
                "upstream observations to explain what changed and which lookups it affected."
            )
            time_context = (
                "\nThe network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name each supported component and mechanism, or use null if uncertain."
        elif programming:
            investigation = (
                "Compare the failed and successful TCP attempts. Use packet and route records "
                "to explain what changed and which traffic it affected."
            )
            time_context = (
                "\nThe network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name each supported component and mechanism, or use null if uncertain."
        elif replication:
            investigation = (
                "Compare operation results by frontend. Use the recorded database and network "
                "observations to establish what changed and when."
            )
            time_context = (
                "\nThe network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name each supported component and mechanism, or use null if uncertain."
        elif control:
            investigation = (
                "Use the recorded intervals to explain when the impact started and how it spread. "
                "Use fresh HTTP probes where they help test your interpretation."
            )
            time_context = (
                "\nThe network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name each supported component and mechanism, or use null if uncertain."
        elif dns:
            investigation = (
                "Compare DNS outcomes by client and resolver address. Inspect router state "
                "and recorded queries. Send fresh DNS probes if they help test your interpretation."
            )
            time_context = (
                "\nThe network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name each supported component and mechanism, or use null if uncertain."
        elif pool:
            investigation = (
                "Compare query measurements and use connection traces and router observations "
                "to explain any change in service."
            )
            time_context = (
                "\nThe network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name the mechanism supported by the evidence."
        elif multisite:
            time_context = (
                "\nExplain each supported cause and the traffic it affects. "
                "Several faults can cause the same symptom. "
                "The network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name each supported component and mechanism, or use null if uncertain."
        elif any(
            "route_history" in tool["inputSchema"]["properties"].get("view", {}).get("enum", [])
            for tool in public["tools"]
        ):
            time_context = (
                "\nCompare the earlier and current intervals as well as the healthy reference. "
                "Scope can include client-rack:<router> and replica-rack:<router>. "
                "Use the device histories when explaining what changed and when. "
                "The network inventory provides context and cannot be cited as evidence.\n"
            )
            mechanism = "Name the mechanism supported by the evidence."
        scope = (
            "Use affected_traffic to list the scope of each supported cause."
            if multisite or pool or dns or control or replication or programming or dns_cache
            else "Express affected_traffic with one or more predicates that apply together. Use\n"
            "service:<name>, forward-via:<router>, replica:<host>, destination-prefix:<CIDR>, or\n"
            "return-via:<router>:<interface> as appropriate. Cite the route table for an exact prefix."
        )
        prompt = f"""{public["incident"].strip()}

{public["environment"].strip()}

You are investigating a live lab using the network MCP tools. Compare baseline and incident request
metrics. {investigation}
{time_context}
Return a structured diagnosis. Set detected to whether the measured service requirement was
violated. {scope}
Use a router, replica, or router:interface for component. {mechanism} Use null for any conclusion that is uncertain or does not apply.

Put your reasoning in explanation. The evidence array contains only distinct bare IDs
such as ["obs-0002", "obs-0003"]. Cite successful observations that support your claims.
You have {self.timeout} seconds and {self.max_calls} network tool calls.
"""
        (inputs / "prompt.txt").write_text(prompt, encoding="utf-8")
        mcp = {
            "command": "/usr/bin/env",
            "args": [
                "-i",
                sys.executable,
                "-I",
                str(Path(stdio.__file__).resolve()),
                str(endpoint),
            ],
            "required": True,
            "tool_timeout_sec": 35,
            "default_tools_approval_mode": "approve",
            "enabled_tools": [tool["name"] for tool in public["tools"]],
        }
        command = self.runtime.command(
            schema, self.artifacts / "diagnosis.json", model=self.model, effort=self.effort, mcp=mcp
        )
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
                    command,
                    cwd=self.work,
                    env=self.runtime.env,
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

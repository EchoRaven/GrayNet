"""Claude driver: a GrayNet-owned tool loop over the Anthropic Messages API.

Like the local-model driver, the model's only actions are the shared network tools
(through the same ToolBroker: budgets, observation IDs, trace) and a
submit_diagnosis tool with the shared answer schema. It never sees the repository,
answer keys, or evaluator. Credentials come from the Anthropic SDK's usual sources
(ANTHROPIC_API_KEY, or an `ant auth login` profile); GrayNet never handles them.

Install the SDK with the optional extra: ``uv sync --extra claude``.
"""

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from graynet.agents.base import Diagnosis
from graynet.agents.codex import (
    CodexAgentError,
    diagnosis_instruction,
    diagnosis_schema,
    parse_diagnosis,
)
from graynet.agents.ollama import CONTINUE, SUBMIT, SUBMIT_INSTRUCTION
from graynet.artifacts.records import write_json
from graynet.artifacts.trajectory import save_trajectory
from graynet.evaluation.integrity import audit_evidence, audit_observations
from graynet.tools.broker import ToolBroker
from graynet.tools.network import NetworkTools, tool_definitions

if TYPE_CHECKING:
    from graynet.agents.registry import DriverConfig, DriverContext

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ClaudeAgentError(RuntimeError):
    """The model failed, refused, stopped early, or broke the answer contract."""


def _client(request_seconds: int):
    try:
        import anthropic
    except ImportError as exc:  # pragma: no cover - depends on the optional extra
        raise ClaudeAgentError(
            "the claude driver needs the Anthropic SDK: run `uv sync --extra claude`"
        ) from exc
    return anthropic, anthropic.Anthropic(timeout=float(request_seconds), max_retries=2)


class ClaudeDriver:
    def __init__(
        self,
        tools: NetworkTools,
        *,
        artifacts: Path,
        model: str | None = None,
        effort: str | None = None,
        timeout_seconds: int = 300,
        max_tool_calls: int = 64,
        runtime_context: Callable[[], dict[str, Any]] | None = None,
        max_tokens: int = 16000,
        request_seconds: int = 300,
        max_nudges: int = 3,
        max_invalid_submissions: int = 3,
        client_factory: Callable[[int], tuple[Any, Any]] = _client,
    ) -> None:
        if (
            type(timeout_seconds) is not int
            or timeout_seconds < 1
            or type(max_tool_calls) is not int
            or max_tool_calls < 1
        ):
            raise ValueError("agent time and tool budgets must be positive integers")
        if effort is not None and effort not in EFFORTS:
            raise ValueError(f"Claude effort must be one of {', '.join(EFFORTS)}")
        self.tools = tools
        self.schema = diagnosis_schema(tools.policy.components)
        self.artifacts = artifacts
        self.model = model or DEFAULT_MODEL
        self.effort = effort or DEFAULT_EFFORT
        self.timeout_seconds = timeout_seconds
        self.max_tool_calls = max_tool_calls
        self.runtime_context = runtime_context
        self.max_tokens = max_tokens
        self.request_seconds = request_seconds
        self.max_nudges = max_nudges
        self.max_invalid_submissions = max_invalid_submissions
        self.client_factory = client_factory
        self.trace: list[dict[str, Any]] = []
        definitions = tool_definitions(tools.policy)
        functions = [
            {
                "type": "function",
                "function": {
                    "name": d["name"],
                    "description": d["description"],
                    "parameters": d["inputSchema"],
                },
            }
            for d in definitions
        ]
        self.tool_specs = [
            *(
                {
                    "name": d["name"],
                    "description": d["description"],
                    "input_schema": d["inputSchema"],
                }
                for d in definitions
            ),
            {
                "name": SUBMIT,
                "description": "Submit the final structured diagnosis. Call exactly once, at the end.",
                "input_schema": self.schema,
            },
        ]
        self.metadata: dict[str, Any] = {
            "driver": "claude",
            "model": self.model,
            "reasoning_effort": self.effort,
            "timeout_seconds": timeout_seconds,
            "max_tool_calls": max_tool_calls,
            "estimated_cost_usd": None,
            "tool_definitions": functions,
            "answer_schema_sha256": hashlib.sha256(
                json.dumps(self.schema, sort_keys=True).encode()
            ).hexdigest(),
            "provider": "anthropic",
            "max_tokens": max_tokens,
            "request_seconds": request_seconds,
            "refusal_fallback": "default",
            "isolation": {
                "mode": "graynet tool loop",
                "model_capabilities": "network tools and submit_diagnosis only; no shell, files, or network",
            },
        }
        self.metadata["tool_definitions_sha256"] = hashlib.sha256(
            json.dumps(functions, sort_keys=True).encode()
        ).hexdigest()
        self._sdk = self._client = None

    def _connect(self) -> None:
        if self._client is None:
            self._sdk, self._client = self.client_factory(self.request_seconds)

    def preflight(self) -> None:
        """Check credentials and the model without spending tokens."""
        self._connect()
        try:
            info = self._client.models.retrieve(self.model)
        except self._sdk.AuthenticationError as exc:
            raise ClaudeAgentError(
                "no valid Anthropic credentials: set ANTHROPIC_API_KEY or run `ant auth login`"
            ) from exc
        except self._sdk.NotFoundError as exc:
            raise ClaudeAgentError(f"unknown Claude model: {self.model}") from exc
        except self._sdk.APIConnectionError as exc:
            raise ClaudeAgentError(f"cannot reach the Anthropic API: {exc}") from exc
        self.metadata.update(
            model_display_name=getattr(info, "display_name", None),
            model_context_tokens=getattr(info, "max_input_tokens", None),
        )

    def _create(self, messages: list[dict[str, Any]], timeout: float):
        try:
            return self._client.with_options(timeout=max(1.0, timeout)).beta.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                output_config={"effort": self.effort},
                cache_control={"type": "ephemeral"},
                betas=[FALLBACK_BETA],
                fallbacks="default",
                tools=self.tool_specs,
                messages=messages,
            )
        except self._sdk.RateLimitError as exc:
            raise ClaudeAgentError("Anthropic rate limit reached after retries") from exc
        except self._sdk.APITimeoutError as exc:
            raise ClaudeAgentError(f"Claude did not answer within {timeout:.0f} seconds") from exc
        except self._sdk.APIStatusError as exc:
            raise ClaudeAgentError(f"Anthropic API error {exc.status_code}: {exc.message}") from exc
        except self._sdk.APIConnectionError as exc:
            raise ClaudeAgentError(f"cannot reach the Anthropic API: {exc}") from exc

    def diagnose(self, incident: str) -> Diagnosis:
        if self.runtime_context is not None:
            self.metadata.update(self.runtime_context())
        if "model_display_name" not in self.metadata:
            self.preflight()
        self.artifacts.mkdir(parents=True, exist_ok=True)
        inputs, logs = self.artifacts / "input", self.artifacts / "logs"
        inputs.mkdir(exist_ok=True)
        logs.mkdir(exist_ok=True)
        instruction = (
            diagnosis_instruction(self.tools, incident, self.timeout_seconds, self.max_tool_calls)
            + SUBMIT_INSTRUCTION
        )
        (inputs / "prompt.txt").write_text(instruction, encoding="utf-8")
        (inputs / "incident.md").write_text(incident, encoding="utf-8")
        (inputs / "environment.md").write_text(self.tools.inventory, encoding="utf-8")
        write_json(inputs / "diagnosis.schema.json", self.schema)
        broker = ToolBroker(
            self.tools, max_calls=self.max_tool_calls, timeout_seconds=self.timeout_seconds + 30
        )
        started = time.monotonic()
        deadline = started + self.timeout_seconds
        events: list[dict[str, Any]] = [
            {"type": "thread.started", "thread_id": f"claude-{int(time.time())}"},
            {"type": "turn.started"},
        ]
        usage = {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
        }
        cache_writes = 0
        messages: list[dict[str, Any]] = [{"role": "user", "content": instruction}]
        counters = {"requests": 0, "nudges": 0, "invalid_submissions": 0, "fallbacks": 0}
        item = 0
        status = "error"
        budget_notice = False

        def emit(kind: str, **fields: Any) -> None:
            nonlocal item
            item += 1
            events.append(
                {"type": "item.completed", "item": {"id": f"item_{item}", "type": kind, **fields}}
            )

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status = "timeout"
                    raise ClaudeAgentError("agent deadline reached without a diagnosis")
                response = self._create(messages, min(remaining, self.request_seconds))
                counters["requests"] += 1
                u = response.usage
                read = getattr(u, "cache_read_input_tokens", 0) or 0
                written = getattr(u, "cache_creation_input_tokens", 0) or 0
                usage["input_tokens"] += (u.input_tokens or 0) + read + written
                usage["cached_input_tokens"] += read
                usage["output_tokens"] += u.output_tokens or 0
                cache_writes += written
                counters["fallbacks"] += sum(b.type == "fallback" for b in response.content)
                if response.stop_reason == "refusal":
                    details = getattr(response, "stop_details", None)
                    category = getattr(details, "category", None) if details else None
                    raise ClaudeAgentError(f"the model declined the task (category: {category})")
                messages.append({"role": "assistant", "content": response.content})
                for block in response.content:
                    if block.type == "text" and block.text.strip():
                        emit("agent_message", text=block.text)
                    elif block.type == "thinking" and getattr(block, "thinking", ""):
                        emit("reasoning", text=block.thinking)
                calls = [b for b in response.content if b.type == "tool_use"]
                if not calls:
                    if response.stop_reason == "pause_turn":
                        continue
                    counters["nudges"] += 1
                    if counters["nudges"] > self.max_nudges:
                        raise ClaudeAgentError("the model stopped without submitting a diagnosis")
                    messages.append({"role": "user", "content": CONTINUE})
                    continue
                results = []
                answer = None
                for call in calls:
                    arguments = call.input if isinstance(call.input, dict) else {}
                    if call.name == SUBMIT:
                        try:
                            answer = self._accept(arguments, broker.trace)
                        except (CodexAgentError, ClaudeAgentError) as exc:
                            counters["invalid_submissions"] += 1
                            error = str(exc).replace("Codex ", "The ")
                            emit(
                                "mcp_tool_call",
                                tool=SUBMIT,
                                arguments=arguments,
                                status="failed",
                                error=error,
                            )
                            if counters["invalid_submissions"] >= self.max_invalid_submissions:
                                raise ClaudeAgentError(f"invalid diagnosis: {error}") from exc
                            results.append(
                                {
                                    "type": "tool_result",
                                    "tool_use_id": call.id,
                                    "content": f"Rejected: {error}. Fix it and submit again.",
                                    "is_error": True,
                                }
                            )
                            continue
                        emit("agent_message", text=json.dumps(arguments))
                        break
                    reply = broker.dispatch(
                        {
                            "jsonrpc": "2.0",
                            "id": len(broker.trace) + 1,
                            "method": "tools/call",
                            "params": {"name": call.name, "arguments": arguments},
                        }
                    )
                    result = reply.get("result") or {}
                    text = "".join(part.get("text", "") for part in result.get("content", []))
                    failed = bool(result.get("isError")) or "error" in reply
                    emit(
                        "mcp_tool_call",
                        server="network",
                        tool=call.name,
                        arguments=arguments,
                        status="failed" if failed else "completed",
                        **({"error": text} if failed else {"result": result}),
                    )
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": call.id,
                            "content": text,
                            "is_error": failed,
                        }
                    )
                if answer is not None:
                    write_json(self.artifacts / "diagnosis.json", asdict(answer))
                    status = "completed"
                    return answer
                if len(broker.trace) >= self.max_tool_calls and not budget_notice:
                    budget_notice = True
                    results.append(
                        {
                            "type": "text",
                            "text": "The network tool budget is exhausted. Call submit_diagnosis now.",
                        }
                    )
                # All results for one assistant turn go back in a single user message.
                messages.append({"role": "user", "content": results})
        finally:
            events.append({"type": "turn.completed", "usage": usage})
            self.trace = broker.trace
            self.metadata.update(
                status=status,
                duration_seconds=time.monotonic() - started,
                exit_code=0 if status == "completed" else 1,
                event_count=len(events),
                turns=1,
                usage=usage,
                cache_creation_input_tokens=cache_writes,
                **counters,
            )
            self.metadata["visibility_audit"] = audit_observations(self.trace)
            self.metadata["tool_calls"] = len(self.trace)
            self.metadata["successful_tool_calls"] = sum(
                entry["status"] == "completed" for entry in self.trace
            )
            (logs / "events.jsonl").write_text(
                "".join(json.dumps(event, default=str) + "\n" for event in events), encoding="utf-8"
            )
            write_json(self.artifacts / "tools.json", self.trace)
            write_json(self.artifacts / "metadata.json", self.metadata)
            save_trajectory(self.artifacts, trace=self.trace, metadata=self.metadata)

    def _accept(self, arguments: dict[str, Any], trace: list[dict[str, Any]]) -> Diagnosis:
        """Apply the same answer contract and evidence checks as the other drivers."""
        if not any(
            entry["status"] == "completed"
            and entry["tool"] not in ("network_inventory", "healthy_reference")
            and entry["result"].get("exit_code", 0) == 0
            for entry in trace
        ):
            raise ClaudeAgentError("inspect the network with the tools before submitting")
        answer = parse_diagnosis(json.dumps(arguments), self.schema)
        evidence = audit_evidence(answer, trace)
        self.metadata["evidence_audit"] = evidence
        if not evidence["passed"]:
            raise ClaudeAgentError(
                "evidence must cite observation_id values from successful network tool calls"
            )
        return answer


def build(context: "DriverContext", config: "DriverConfig") -> ClaudeDriver:
    """Plugin factory registered as the ``claude`` entry point in ``graynet.drivers``."""
    return ClaudeDriver(
        context.tools,
        artifacts=context.artifacts,
        model=config.model,
        effort=config.reasoning_effort,
        timeout_seconds=config.timeout_seconds,
        max_tool_calls=config.max_tool_calls,
        runtime_context=context.runtime_context,
    )

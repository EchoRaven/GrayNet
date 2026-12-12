"""Local-model driver: a GrayNet-owned tool loop over an Ollama chat endpoint.

The model never gets a shell, files, or the network. Its only actions are the
same network tools the Codex driver uses, called through the same ToolBroker
(budgets, observation IDs, trace), plus a submit_diagnosis tool that takes the
same answer schema. Events are written in the Codex event format, so token
accounting, trajectories, and the judge work unchanged.
"""

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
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
from graynet.artifacts.records import write_json
from graynet.artifacts.trajectory import save_trajectory
from graynet.evaluation.integrity import audit_evidence, audit_observations
from graynet.tools.broker import ToolBroker
from graynet.tools.network import NetworkTools, tool_definitions

if TYPE_CHECKING:
    from graynet.agents.registry import DriverConfig, DriverContext

DEFAULT_MODEL = "qwen3:8b"
DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
SUBMIT = "submit_diagnosis"
SUBMIT_INSTRUCTION = (
    "\n\nWhen you have finished investigating, call the submit_diagnosis tool exactly once "
    "with your structured diagnosis. Do not answer in plain text."
)
CONTINUE = (
    "Continue the investigation: call a network tool, or call submit_diagnosis with your "
    "final structured diagnosis."
)


class LocalModelError(RuntimeError):
    """The local model failed, stopped early, or broke the answer contract."""


class OllamaDriver:
    def __init__(
        self,
        tools: NetworkTools,
        *,
        artifacts: Path,
        model: str | None = None,
        effort: str | None = None,
        timeout_seconds: int = 300,
        max_tool_calls: int = 64,
        endpoint: str | None = None,
        runtime_context: Callable[[], dict[str, Any]] | None = None,
        num_ctx: int = 32768,
        max_reply_tokens: int = 4096,
        request_seconds: int = 180,
        observation_chars: int = 8000,
        context_chars: int = 90000,
        max_nudges: int = 3,
        max_invalid_submissions: int = 3,
    ) -> None:
        if (
            type(timeout_seconds) is not int
            or timeout_seconds < 1
            or type(max_tool_calls) is not int
            or max_tool_calls < 1
        ):
            raise ValueError("agent time and tool budgets must be positive integers")
        if effort not in (None, "none", "low", "medium", "high"):
            raise ValueError("local reasoning effort must be none, low, medium, or high")
        self.tools = tools
        self.schema = diagnosis_schema(tools.policy.components)
        self.artifacts = artifacts
        self.model = model or os.environ.get("GRAYNET_OLLAMA_MODEL", DEFAULT_MODEL)
        self.effort = effort or "none"
        # Thinking models reason before answering only when effort asks for it.
        self.think = self.effort in ("medium", "high")
        self.endpoint = (endpoint or os.environ.get("GRAYNET_OLLAMA_URL", DEFAULT_ENDPOINT)).rstrip(
            "/"
        )
        if not self.endpoint.startswith(("http://", "https://")):
            raise ValueError("the Ollama endpoint must be an http(s) URL")
        self.timeout_seconds = timeout_seconds
        self.max_tool_calls = max_tool_calls
        self.runtime_context = runtime_context
        self.num_ctx = num_ctx
        # A thinking model can reason without end; bound each reply and request so one
        # runaway turn cannot consume the whole investigation deadline.
        self.max_reply_tokens = max_reply_tokens
        self.request_seconds = request_seconds
        self.observation_chars = observation_chars
        self.context_chars = context_chars
        self.max_nudges = max_nudges
        self.max_invalid_submissions = max_invalid_submissions
        self.trace: list[dict[str, Any]] = []
        functions = [
            {
                "type": "function",
                "function": {
                    "name": definition["name"],
                    "description": definition["description"],
                    "parameters": definition["inputSchema"],
                },
            }
            for definition in tool_definitions(tools.policy)
        ]
        self.metadata: dict[str, Any] = {
            "driver": "ollama",
            "model": self.model,
            "reasoning_effort": self.effort,
            "timeout_seconds": timeout_seconds,
            "max_tool_calls": max_tool_calls,
            "estimated_cost_usd": 0.0,
            "tool_definitions": functions,
            "answer_schema_sha256": hashlib.sha256(
                json.dumps(self.schema, sort_keys=True).encode()
            ).hexdigest(),
            "provider": "ollama",
            "provider_endpoint": self.endpoint,
            "num_ctx": num_ctx,
            "max_reply_tokens": max_reply_tokens,
            "request_seconds": request_seconds,
            "observation_char_limit": observation_chars,
            "context_char_limit": context_chars,
            "isolation": {
                "mode": "graynet tool loop",
                "model_capabilities": "network tools and submit_diagnosis only; no shell, files, or network",
            },
        }
        self.metadata["tool_definitions_sha256"] = hashlib.sha256(
            json.dumps(functions, sort_keys=True).encode()
        ).hexdigest()
        self.functions = [
            *functions,
            {
                "type": "function",
                "function": {
                    "name": SUBMIT,
                    "description": "Submit the final structured diagnosis. Call exactly once, at the end.",
                    "parameters": self.schema,
                },
            },
        ]

    # -- Ollama HTTP API -------------------------------------------------------
    def _request(self, path: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            f"{self.endpoint}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="GET" if payload is None else "POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=max(1.0, timeout)) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise LocalModelError(f"Ollama {path} failed ({exc.code}): {detail}") from exc
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
                raise LocalModelError(
                    f"Ollama {path} did not answer within {timeout:.0f} seconds"
                ) from exc
            raise LocalModelError(f"Ollama is unreachable at {self.endpoint}: {exc}") from exc

    def preflight(self) -> None:
        version = self._request("/api/version", None, 10).get("version")
        tags = self._request("/api/tags", None, 10).get("models", [])
        match = next(
            (m for m in tags if m.get("name") == self.model or m.get("model") == self.model), None
        )
        if match is None:
            raise LocalModelError(
                f"model {self.model} is not available locally; run: ollama pull {self.model}"
            )
        show = self._request("/api/show", {"model": self.model}, 30)
        details = show.get("details") or {}
        capabilities = show.get("capabilities") or []
        if capabilities and "tools" not in capabilities:
            raise LocalModelError(f"model {self.model} does not support tool calling")
        if self.think and capabilities and "thinking" not in capabilities:
            raise LocalModelError(f"model {self.model} does not support thinking effort")
        self.metadata.update(
            ollama_version=version,
            model_digest=match.get("digest"),
            model_details={
                key: details.get(key)
                for key in ("family", "parameter_size", "quantization_level", "format")
            },
            model_capabilities=capabilities,
        )

    # -- Agent loop --------------------------------------------------------------
    def _compact(self, messages: list[dict[str, Any]]) -> int:
        """Elide the oldest tool outputs until the history fits the context budget.

        The newest observation is never shortened: the model has not read it yet.
        """
        elided = 0
        total = sum(len(str(m.get("content", ""))) for m in messages)
        tool_indexes = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        newest = tool_indexes[-1] if tool_indexes else None
        for index, message in enumerate(messages):
            if total <= self.context_chars:
                break
            if message.get("role") != "tool" or message.get("elided") or index == newest:
                continue
            content = message["content"]
            short = content[:400] + "\n[older observation shortened to fit the context window]"
            total -= len(content) - len(short)
            message["content"], message["elided"] = short, True
            elided += 1
        return elided

    def _chat(self, messages: list[dict[str, Any]], timeout: float) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": [{k: v for k, v in m.items() if k != "elided"} for m in messages],
            "tools": self.functions,
            "stream": False,
            "think": self.think,
            "options": {"num_ctx": self.num_ctx, "num_predict": self.max_reply_tokens},
        }
        return self._request("/api/chat", payload, timeout)

    def diagnose(self, incident: str) -> Diagnosis:
        if self.runtime_context is not None:
            self.metadata.update(self.runtime_context())
        if "ollama_version" not in self.metadata:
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
            {"type": "thread.started", "thread_id": f"ollama-{int(time.time())}"},
            {"type": "turn.started"},
        ]
        usage = {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
        }
        messages: list[dict[str, Any]] = [{"role": "user", "content": instruction}]
        counters = {"requests": 0, "nudges": 0, "invalid_submissions": 0, "elided_observations": 0}
        item = 0
        status = "error"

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
                    raise LocalModelError("agent deadline reached without a diagnosis")
                counters["elided_observations"] += self._compact(messages)
                response = self._chat(messages, min(remaining, self.request_seconds))
                counters["requests"] += 1
                usage["input_tokens"] += int(response.get("prompt_eval_count") or 0)
                usage["output_tokens"] += int(response.get("eval_count") or 0)
                message = response.get("message") or {}
                content = message.get("content") or ""
                thinking = message.get("thinking") or ""
                calls = message.get("tool_calls") or []
                messages.append({"role": "assistant", "content": content, "tool_calls": calls})
                if thinking.strip():
                    emit("reasoning", text=thinking)
                if content.strip():
                    emit("agent_message", text=content)
                if not calls:
                    counters["nudges"] += 1
                    if counters["nudges"] > self.max_nudges:
                        raise LocalModelError("the model stopped without submitting a diagnosis")
                    messages.append({"role": "user", "content": CONTINUE})
                    continue
                for call in calls:
                    function = call.get("function") or {}
                    name = function.get("name")
                    arguments = function.get("arguments") or {}
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except ValueError:
                            arguments = {"unparsed": arguments}
                    if name == SUBMIT:
                        try:
                            answer = self._accept(arguments, broker.trace)
                        except (CodexAgentError, LocalModelError) as exc:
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
                                raise LocalModelError(f"invalid diagnosis: {error}") from exc
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_name": SUBMIT,
                                    "content": f"Rejected: {error}. Fix it and submit again.",
                                }
                            )
                            continue
                        emit("agent_message", text=json.dumps(arguments))
                        write_json(self.artifacts / "diagnosis.json", asdict(answer))
                        status = "completed"
                        return answer
                    reply = broker.dispatch(
                        {
                            "jsonrpc": "2.0",
                            "id": len(broker.trace) + 1,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": arguments},
                        }
                    )
                    result = reply.get("result") or {}
                    text = "".join(part.get("text", "") for part in result.get("content", []))
                    failed = bool(result.get("isError")) or "error" in reply
                    emit(
                        "mcp_tool_call",
                        server="network",
                        tool=name,
                        arguments=arguments,
                        status="failed" if failed else "completed",
                        **({"error": text} if failed else {"result": result}),
                    )
                    if len(text) > self.observation_chars:
                        text = (
                            text[: self.observation_chars]
                            + f"\n[truncated {len(text) - self.observation_chars} characters]"
                        )
                    messages.append({"role": "tool", "tool_name": name, "content": text})
                if len(broker.trace) >= self.max_tool_calls and not counters.get("budget_notice"):
                    counters["budget_notice"] = 1
                    messages.append(
                        {
                            "role": "user",
                            "content": "The network tool budget is exhausted. Call submit_diagnosis now.",
                        }
                    )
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
                **counters,
            )
            self.metadata["visibility_audit"] = audit_observations(self.trace)
            self.metadata["tool_calls"] = len(self.trace)
            self.metadata["successful_tool_calls"] = sum(
                entry["status"] == "completed" for entry in self.trace
            )
            (logs / "events.jsonl").write_text(
                "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
            )
            write_json(self.artifacts / "tools.json", self.trace)
            write_json(self.artifacts / "metadata.json", self.metadata)
            save_trajectory(self.artifacts, trace=self.trace, metadata=self.metadata)

    def _accept(self, arguments: dict[str, Any], trace: list[dict[str, Any]]) -> Diagnosis:
        """Apply the same answer contract and evidence checks as the Codex driver."""
        if not any(
            entry["status"] == "completed"
            and entry["tool"] not in ("network_inventory", "healthy_reference")
            and entry["result"].get("exit_code", 0) == 0
            for entry in trace
        ):
            raise LocalModelError("inspect the network with the tools before submitting")
        answer = parse_diagnosis(json.dumps(arguments), self.schema)
        evidence = audit_evidence(answer, trace)
        self.metadata["evidence_audit"] = evidence
        if not evidence["passed"]:
            raise LocalModelError(
                "evidence must cite observation_id values from successful network tool calls"
            )
        return answer


def build(context: "DriverContext", config: "DriverConfig") -> OllamaDriver:
    """Plugin factory registered as the ``ollama`` entry point in ``graynet.drivers``."""
    return OllamaDriver(
        context.tools,
        artifacts=context.artifacts,
        model=config.model,
        effort=config.reasoning_effort,
        timeout_seconds=config.timeout_seconds,
        max_tool_calls=config.max_tool_calls,
        runtime_context=context.runtime_context,
    )

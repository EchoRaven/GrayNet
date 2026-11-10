"""Tool-free Codex evaluators for container and local evaluation sessions."""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from graynet.evaluation.models import Completion, CompletionError, CompletionInterrupted
from graynet.runtime.auth import resolve_auth_file
from graynet.runtime.catalog import preflight_model
from graynet.runtime.codex import (
    IsolatedCodexSession,
    SessionError,
    SessionInterrupted,
    parse_events,
)
from graynet.runtime.local_codex import prepare_local_codex

DEFAULT_FABRIC_JUDGE_MODEL = "gpt-6-astra"
DEFAULT_FABRIC_JUDGE_EFFORT = "medium"


class CodexJudgmentModel:
    def __init__(
        self,
        *,
        model: str,
        effort: str,
        auth_file: Path,
        timeout_seconds: int = 120,
        image: str = "graynet-codex:0.1",
    ):
        if not model or not effort or type(timeout_seconds) is not int or timeout_seconds < 1:
            raise ValueError(
                "judge model, reasoning effort, and positive deadline must be explicit"
            )
        self.model, self.effort, self.auth_file = model, effort, auth_file
        self.timeout_seconds, self.image = timeout_seconds, image
        self._identity: dict[str, Any] | None = None

    def preflight(self) -> None:
        runtime = preflight_model(self.image, self.auth_file, self.model, self.effort)
        self.image, self.model, self.effort = runtime.image_id, runtime.model, runtime.effort
        self.provider_hosts = runtime.provider_hosts
        self._identity = {
            "driver": "codex",
            "model": self.model,
            "reasoning_effort": self.effort,
            "timeout_seconds": self.timeout_seconds,
            "image_id": runtime.image_id,
            "cli_version": runtime.cli_version,
        }

    @property
    def identity(self) -> dict[str, Any]:
        if self._identity is None:
            raise ValueError("judge model must pass preflight before evaluation")
        return dict(self._identity)

    def complete(self, prompt: str, schema: dict[str, Any]) -> Completion:
        identity = self.identity
        session = IsolatedCodexSession(
            image=identity["image_id"],
            model=self.model,
            effort=self.effort,
            auth_file=self.auth_file,
            provider_hosts=self.provider_hosts,
            timeout_seconds=self.timeout_seconds,
            role="judge",
        )
        error = None
        interrupted = False
        try:
            output = session.run(prompt, schema)
        except (SessionError, SessionInterrupted) as exc:
            output = exc.output
            error = str(exc)
            interrupted = isinstance(exc, SessionInterrupted)
        events, usage = parse_events(output.stdout)
        metadata = {**identity, **output.metadata, "usage": usage, "estimated_cost_usd": None}
        text = next(
            (
                event["item"].get("text")
                for event in reversed(events)
                if event.get("type") == "item.completed"
                and isinstance(event.get("item"), dict)
                and event["item"].get("type") == "agent_message"
            ),
            None,
        )
        tool_types = {"command_execution", "mcp_tool_call", "web_search", "file_change"}
        if any(
            event["item"].get("type") in tool_types
            for event in events
            if isinstance(event.get("item"), dict)
        ):
            error = "judge attempted to use a forbidden tool"
            metadata["status"] = "error"
        completion = Completion(text, output.stdout, output.stderr, metadata, output.proxy_log)
        if interrupted:
            raise CompletionInterrupted(completion)
        if error is not None:
            raise CompletionError(error, completion)
        return completion


class LocalCodexJudgmentModel:
    """Judge fabric evidence locally through the same evaluation OAuth boundary."""

    def __init__(
        self,
        *,
        model: str,
        effort: str,
        timeout_seconds: int = 120,
        auth_file: Path | None = None,
    ) -> None:
        if not model or not effort or not 1 <= timeout_seconds <= 600:
            raise ValueError("the judge requires a model, reasoning effort, and 1 to 600 seconds")
        self.model, self.effort, self.timeout_seconds = model, effort, timeout_seconds
        self.auth_file = auth_file
        self._identity: dict[str, Any] | None = None

    def preflight(self) -> None:
        """Check the evaluation login before a live or saved-case evaluation."""
        self.auth_file = resolve_auth_file(self.auth_file)
        with tempfile.TemporaryDirectory(prefix="gn-judge-", dir="/tmp") as temp:
            runtime = prepare_local_codex(Path(temp), self.auth_file)
        self._identity = {
            "driver": "codex",
            "transport": "local-evaluation-oauth",
            "model": self.model,
            "reasoning_effort": self.effort,
            "timeout_seconds": self.timeout_seconds,
            "cli_version": runtime.cli_version,
        }

    @property
    def identity(self) -> dict[str, Any]:
        if self._identity is None:
            raise ValueError("judge model must pass preflight before evaluation")
        return dict(self._identity)

    def complete(self, prompt: str, schema: dict[str, Any]) -> Completion:
        """Run a fresh session with the rubric as its only input and no MCP tools."""
        identity = self.identity
        with tempfile.TemporaryDirectory(prefix="gn-judge-", dir="/tmp") as temp:
            work = Path(temp)
            runtime = prepare_local_codex(work, self.auth_file)
            if runtime.cli_version != identity["cli_version"]:
                raise ValueError("Codex CLI version changed after judge preflight")
            schema_path = work / "schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            response = work / "answer.json"
            command = runtime.command(schema_path, response, model=self.model, effort=self.effort)
            error = None
            status = "completed"
            try:
                with (
                    (work / "events.jsonl").open("w") as stdout,
                    (work / "stderr.txt").open("w") as stderr,
                ):
                    process = subprocess.run(
                        command,
                        cwd=work,
                        env=runtime.env,
                        input=prompt,
                        text=True,
                        stdout=stdout,
                        stderr=stderr,
                        timeout=self.timeout_seconds,
                        check=False,
                    )
                if process.returncode:
                    error = f"judge CLI exited with status {process.returncode}"
            except subprocess.TimeoutExpired:
                error, status = "judge timed out", "timeout"
            except KeyboardInterrupt:
                error, status = "judge interrupted", "interrupted"
            events = (work / "events.jsonl").read_text(encoding="utf-8")
            stderr_text = (work / "stderr.txt").read_text(encoding="utf-8")
            answer = response.read_text(encoding="utf-8") if response.is_file() else None
        parsed, usage = parse_events(events)
        if any(
            event.get("item", {}).get("type")
            in {"command_execution", "mcp_tool_call", "web_search", "file_change"}
            for event in parsed
        ):
            error = "judge attempted to use a forbidden tool"
        if error is None and (answer is None or not usage.get("output_tokens")):
            error = "judge did not return a completed response"
        if error is not None and status == "completed":
            status = "error"
        completion = Completion(
            answer, events, stderr_text, {**identity, "status": status, "usage": usage}
        )
        if status == "interrupted":
            raise CompletionInterrupted(completion)
        if error is not None:
            raise CompletionError(error, completion)
        return completion

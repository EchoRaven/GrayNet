import subprocess
import threading
from types import SimpleNamespace

import pytest

from graynet.agents.claude import FALLBACK_BETA, SUBMIT, ClaudeAgentError, ClaudeDriver
from graynet.agents.codex import diagnosis_instruction
from graynet.agents.registry import available_drivers
from graynet.tools.network import NetworkTools

ANSWER = {
    "detected": True,
    "component": "r1:eth3",
    "mechanism": "congestion",
    "explanation": "The forwarding path is congested.",
    "evidence": ["obs-0001"],
}
ROUTE = {"node": "r1", "argv": ["ip", "-j", "route", "show"]}


class SDK:
    """The exception classes the driver catches, without the real SDK."""

    class APIError(Exception):
        pass

    class APIStatusError(APIError):
        def __init__(self, status_code=500, message="boom"):
            super().__init__(message)
            self.status_code, self.message = status_code, message

    class AuthenticationError(APIStatusError):
        pass

    class NotFoundError(APIStatusError):
        pass

    class RateLimitError(APIStatusError):
        pass

    class APIConnectionError(APIError):
        pass

    class APITimeoutError(APIConnectionError):
        pass


def tools() -> NetworkTools:
    return NetworkTools(
        "Only public network context",
        lab_name="test",
        workload_lock=threading.Lock(),
        executor=lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, '[{"dst":"10.2.0.0/24","dev":"eth3","gateway":"10.12.0.2"}]', ""
        ),
    )


class Requests:
    """Live view of the Messages requests sent so far (options calls excluded)."""

    def __init__(self, sent):
        self.sent = sent

    def __getitem__(self, index):
        return [r for r in self.sent if "options" not in r][index]


def tool_use(name, arguments, block_id):
    return SimpleNamespace(type="tool_use", name=name, input=arguments, id=block_id)


def response(*blocks, stop="tool_use", read=0, written=0, fresh=100, output=10):
    usage = SimpleNamespace(
        input_tokens=fresh,
        cache_read_input_tokens=read,
        cache_creation_input_tokens=written,
        output_tokens=output,
    )
    return SimpleNamespace(content=list(blocks), stop_reason=stop, usage=usage, stop_details=None)


def driver_with(tmp_path, replies, **kwargs):
    sent = []

    class Messages:
        def create(self, **request):
            # Snapshot the history, as the real SDK serializes it at call time.
            sent.append({**request, "messages": list(request["messages"])})
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

    class Client:
        models = SimpleNamespace(
            retrieve=lambda model: SimpleNamespace(
                display_name="Claude Test", max_input_tokens=10**6
            )
        )
        beta = SimpleNamespace(messages=Messages())

        def with_options(self, **options):
            sent.append({"options": options})
            return self

    driver = ClaudeDriver(
        tools(),
        artifacts=tmp_path / "agent",
        timeout_seconds=60,
        client_factory=lambda seconds: (SDK, Client()),
        **kwargs,
    )
    return driver, Requests(sent), sent


def test_claude_investigates_then_submits_with_the_shared_contract(tmp_path):
    driver, requests, _ = driver_with(
        tmp_path,
        [
            response(
                SimpleNamespace(type="text", text="Checking routes."),
                tool_use("run_command", ROUTE, "t1"),
            ),
            response(tool_use(SUBMIT, ANSWER, "t2"), read=900, written=50, fresh=20, output=30),
        ],
    )
    answer = driver.diagnose("Throughput is poor.")
    assert answer.component == "r1:eth3" and answer.evidence == ("obs-0001",)
    meta = driver.metadata
    assert meta["status"] == "completed" and meta["driver"] == "claude"
    assert meta["model"] == "claude-opus-5-5" and meta["reasoning_effort"] == "high"
    assert meta["usage"]["input_tokens"] == 100 + 20 + 900 + 50
    assert meta["usage"]["cached_input_tokens"] == 900 and meta["usage"]["output_tokens"] == 40
    first = requests[0]
    assert first["model"] == "claude-opus-5-5" and first["output_config"] == {"effort": "high"}
    assert first["betas"] == [FALLBACK_BETA] and first["fallbacks"] == "default"
    assert first["cache_control"] == {"type": "ephemeral"} and "thinking" not in first
    assert [t["name"] for t in first["tools"]][-1] == SUBMIT
    prompt = first["messages"][0]["content"]
    assert prompt.startswith(diagnosis_instruction(driver.tools, "Throughput is poor.", 60, 64))
    # The tool result returns in one user message tied to the tool_use id.
    results = requests[1]["messages"][-1]["content"]
    assert results[0]["tool_use_id"] == "t1" and "obs-0001" in results[0]["content"]
    assert (tmp_path / "agent" / "trajectory.md").exists()


def test_rejected_submission_is_returned_as_an_error_result(tmp_path):
    driver, requests, _ = driver_with(
        tmp_path,
        [
            response(tool_use(SUBMIT, ANSWER, "early")),
            response(tool_use("run_command", ROUTE, "t1")),
            response(tool_use(SUBMIT, ANSWER, "t2")),
        ],
    )
    assert driver.diagnose("slow").component == "r1:eth3"
    rejected = requests[1]["messages"][-1]["content"][0]
    assert rejected["is_error"] and "inspect the network" in rejected["content"]
    assert driver.metadata["invalid_submissions"] == 1


def test_refusal_and_silent_stops_are_agent_errors(tmp_path):
    driver, _, _ = driver_with(tmp_path, [response(stop="refusal")])
    with pytest.raises(ClaudeAgentError, match="declined"):
        driver.diagnose("slow")
    assert driver.metadata["status"] == "error"
    talk = SimpleNamespace(type="text", text="All good.")
    driver, requests, _ = driver_with(tmp_path, [response(talk, stop="end_turn") for _ in range(4)])
    with pytest.raises(ClaudeAgentError, match="without submitting"):
        driver.diagnose("slow")
    assert requests[1]["messages"][-1]["content"].startswith("Continue the investigation")


def test_api_errors_and_timeouts_are_reported_plainly(tmp_path):
    driver, _, sent = driver_with(tmp_path, [SDK.APITimeoutError("slow")], request_seconds=120)
    with pytest.raises(ClaudeAgentError, match="did not answer within 60 seconds"):
        driver.diagnose("slow")
    # Capped by the 60-second agent deadline, not the 120-second request limit.
    assert 59 < sent[0]["options"]["timeout"] <= 60
    driver, _, _ = driver_with(tmp_path, [SDK.APIStatusError(400, "bad field")])
    with pytest.raises(ClaudeAgentError, match="API error 400: bad field"):
        driver.diagnose("slow")


def test_preflight_explains_missing_credentials(tmp_path):
    def denied(model):
        raise SDK.AuthenticationError(401, "invalid x-api-key")

    client = SimpleNamespace(models=SimpleNamespace(retrieve=denied))
    driver = ClaudeDriver(tools(), artifacts=tmp_path, client_factory=lambda s: (SDK, client))
    with pytest.raises(ClaudeAgentError, match="ANTHROPIC_API_KEY or run `ant auth login`"):
        driver.preflight()


def test_effort_and_registration(tmp_path):
    assert ClaudeDriver(tools(), artifacts=tmp_path, effort="max").effort == "max"
    with pytest.raises(ValueError, match="effort"):
        ClaudeDriver(tools(), artifacts=tmp_path, effort="extreme")
    assert "claude" in available_drivers()

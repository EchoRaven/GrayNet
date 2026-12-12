import json
import subprocess
import threading
from pathlib import Path

import pytest

from graynet.agents.codex import diagnosis_instruction
from graynet.agents.ollama import SUBMIT, LocalModelError, OllamaDriver
from graynet.agents.registry import DriverConfig, DriverContext, available_drivers, create_driver
from graynet.tools.network import NetworkTools

ANSWER = {
    "detected": True,
    "component": "r1:eth3",
    "mechanism": "congestion",
    "explanation": "The forwarding path is congested.",
    "evidence": ["obs-0001"],
}
ROUTE = {"node": "r1", "argv": ["ip", "-j", "route", "show"]}


def tools() -> NetworkTools:
    return NetworkTools(
        "Only public network context",
        lab_name="test",
        workload_lock=threading.Lock(),
        executor=lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, '[{"dst":"10.2.0.0/24","dev":"eth3","gateway":"10.12.0.2"}]', ""
        ),
    )


def call(name: str, arguments: dict) -> dict:
    return {"function": {"name": name, "arguments": arguments}}


def reply(*calls: dict, content: str = "", prompt: int = 100, output: int = 10) -> dict:
    return {
        "message": {"role": "assistant", "content": content, "tool_calls": list(calls)},
        "prompt_eval_count": prompt,
        "eval_count": output,
    }


def scripted(
    tmp_path: Path, monkeypatch, replies: list[dict], **kwargs
) -> tuple[OllamaDriver, list]:
    driver = OllamaDriver(tools(), artifacts=tmp_path / "agent", timeout_seconds=30, **kwargs)
    sent = []

    def request(path, payload, timeout):
        if path == "/api/version":
            return {"version": "0.test"}
        if path == "/api/tags":
            return {"models": [{"name": driver.model, "digest": "sha256:abc"}]}
        if path == "/api/show":
            return {
                "details": {"family": "qwen3", "parameter_size": "8B"},
                "capabilities": ["tools"],
            }
        assert path == "/api/chat"
        sent.append(json.loads(json.dumps(payload)))
        return replies.pop(0)

    monkeypatch.setattr(driver, "_request", request)
    return driver, sent


def test_driver_investigates_then_submits_through_the_shared_contract(tmp_path, monkeypatch):
    driver, sent = scripted(
        tmp_path,
        monkeypatch,
        [reply(call("run_command", ROUTE)), reply(call(SUBMIT, ANSWER), prompt=200, output=20)],
    )
    answer = driver.diagnose("Throughput is poor.")
    assert answer.component == "r1:eth3" and answer.evidence == ("obs-0001",)
    assert [entry["observation_id"] for entry in driver.trace] == ["obs-0001"]
    meta = driver.metadata
    assert meta["status"] == "completed" and meta["driver"] == "ollama"
    assert meta["usage"]["input_tokens"] == 300 and meta["usage"]["output_tokens"] == 30
    assert meta["model_details"]["parameter_size"] == "8B" and meta["evidence_audit"]["passed"]
    # Same task prompt as Codex, plus the submit instruction; same tools plus submit.
    prompt = sent[0]["messages"][0]["content"]
    assert prompt.startswith(diagnosis_instruction(driver.tools, "Throughput is poor.", 30, 64))
    names = [tool["function"]["name"] for tool in sent[0]["tools"]]
    assert names[-1] == SUBMIT and "run_command" in names
    assert sent[0]["think"] is False
    assert sent[0]["options"] == {"num_ctx": 32768, "num_predict": 4096}
    # The tool result reaches the model with its observation id.
    assert "obs-0001" in sent[1]["messages"][-1]["content"]
    for name in (
        "diagnosis.json",
        "tools.json",
        "metadata.json",
        "trajectory.md",
        "logs/events.jsonl",
    ):
        assert (tmp_path / "agent" / name).exists()
    trajectory = (tmp_path / "agent" / "trajectory.md").read_text(encoding="utf-8")
    assert "run_command" in trajectory


def test_bad_submissions_are_returned_to_the_model_for_correction(tmp_path, monkeypatch):
    early = call(SUBMIT, ANSWER)  # Before any network observation exists.
    wrong_label = call(SUBMIT, {**ANSWER, "component": "r9:eth9"})
    driver, sent = scripted(
        tmp_path,
        monkeypatch,
        [
            reply(early),
            reply(call("run_command", ROUTE)),
            reply(wrong_label),
            reply(call(SUBMIT, ANSWER)),
        ],
    )
    assert driver.diagnose("slow").component == "r1:eth3"
    assert driver.metadata["invalid_submissions"] == 2
    feedback = [m["content"] for m in sent[-1]["messages"] if m["role"] == "tool"]
    assert any("inspect the network" in text for text in feedback)
    assert any("vocabulary" in text for text in feedback)


def test_model_that_never_submits_is_an_agent_error(tmp_path, monkeypatch):
    driver, _ = scripted(
        tmp_path, monkeypatch, [reply(content="I think it is fine.") for _ in range(4)]
    )
    with pytest.raises(LocalModelError, match="without submitting"):
        driver.diagnose("slow")
    assert driver.metadata["status"] == "error" and driver.metadata["nudges"] == 4
    assert (tmp_path / "agent" / "metadata.json").exists()


def test_exhausted_tool_budget_asks_for_the_diagnosis(tmp_path, monkeypatch):
    driver, sent = scripted(
        tmp_path,
        monkeypatch,
        [reply(call("run_command", ROUTE)), reply(call(SUBMIT, ANSWER))],
        max_tool_calls=1,
    )
    driver.diagnose("slow")
    assert "budget is exhausted" in sent[1]["messages"][-1]["content"]


def test_preflight_requires_a_local_tool_capable_model(tmp_path, monkeypatch):
    driver = OllamaDriver(tools(), artifacts=tmp_path, model="qwen3:4b")
    monkeypatch.setattr(
        driver,
        "_request",
        lambda path, payload, timeout: (
            {"version": "x"} if path == "/api/version" else {"models": [{"name": "qwen3:8b"}]}
        ),
    )
    with pytest.raises(LocalModelError, match="ollama pull qwen3:4b"):
        driver.preflight()
    driver = OllamaDriver(tools(), artifacts=tmp_path, model="qwen3:8b")
    monkeypatch.setattr(
        driver,
        "_request",
        lambda path, payload, timeout: {
            "/api/version": {"version": "x"},
            "/api/tags": {"models": [{"name": "qwen3:8b"}]},
            "/api/show": {"capabilities": ["completion"]},
        }[path],
    )
    with pytest.raises(LocalModelError, match="tool calling"):
        driver.preflight()


def test_long_histories_shorten_the_oldest_observations(tmp_path):
    driver = OllamaDriver(tools(), artifacts=tmp_path, context_chars=3500)
    messages = [{"role": "user", "content": "x" * 500}] + [
        {"role": "tool", "content": str(i) * 1000} for i in range(5)
    ]
    assert driver._compact(messages) >= 2
    assert messages[1]["elided"] and "shortened" in messages[1]["content"]
    assert not messages[-1].get("elided")
    assert sum(len(m["content"]) for m in messages) <= 3500
    # Even when the budget cannot be met, the newest observation stays whole.
    tight = OllamaDriver(tools(), artifacts=tmp_path, context_chars=10)
    tight._compact(messages)
    assert messages[-1]["content"] == "4" * 1000


def test_effort_selects_thinking_and_rejects_unknown_values(tmp_path):
    assert OllamaDriver(tools(), artifacts=tmp_path, effort="high").think is True
    assert OllamaDriver(tools(), artifacts=tmp_path).think is False
    with pytest.raises(ValueError, match="reasoning effort"):
        OllamaDriver(tools(), artifacts=tmp_path, effort="xhigh")


def test_slow_replies_are_bounded_and_reported_as_timeouts(tmp_path, monkeypatch):
    driver = OllamaDriver(tools(), artifacts=tmp_path / "agent", timeout_seconds=600)
    waits = []

    def slow(request, timeout):
        waits.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr("graynet.agents.ollama.urllib.request.urlopen", slow)
    monkeypatch.setattr(driver, "preflight", lambda: driver.metadata.update(ollama_version="x"))
    with pytest.raises(LocalModelError, match="did not answer within 180 seconds"):
        driver.diagnose("slow")
    assert waits == [180]  # Each request is capped below the 600-second agent deadline.


def test_a_reply_cut_off_mid_thought_is_nudged_to_continue(tmp_path, monkeypatch):
    cut_off = {"message": {"role": "assistant", "content": "", "thinking": "Let me consider"}}
    driver, sent = scripted(
        tmp_path,
        monkeypatch,
        [cut_off, reply(call("run_command", ROUTE)), reply(call(SUBMIT, ANSWER))],
    )
    assert driver.diagnose("slow").component == "r1:eth3"
    assert driver.metadata["nudges"] == 1
    assert sent[1]["messages"][-1]["content"].startswith("Continue the investigation")


def test_registry_builds_the_ollama_driver(tmp_path):
    assert "ollama" in available_drivers()
    driver = create_driver(
        "ollama",
        DriverContext(tools(), tmp_path / "auth.json", tmp_path / "agent", lambda: {}),
        DriverConfig("qwen3:4b", None, 120, 40),
    )
    assert isinstance(driver, OllamaDriver)
    assert (driver.model, driver.timeout_seconds, driver.max_tool_calls) == ("qwen3:4b", 120, 40)

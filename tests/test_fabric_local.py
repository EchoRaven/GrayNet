import hashlib
import json
import socket
from dataclasses import asdict
from pathlib import Path

import pytest

from graynet.agents.base import FabricDiagnosis
from graynet.artifacts.atif.trajectory import Trajectory
from graynet.artifacts.records import RunArtifacts
from graynet.evaluation.models import Completion
from graynet.evaluation.validation import ValidationReport
from graynet.execution.fabric import fabric_lock, run_local_fabric
from graynet.scenarios.definitions import load_case

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def local_runtime(tmp_path, monkeypatch):
    case = load_case(ROOT / "cases/http_body_truncated")
    events = []

    class Backend:
        def __init__(self):
            content = (case.directory / "scenario.yaml").read_text()
            self.evidence = {
                "phases": {},
                "source_snapshot": {
                    "cases/http_body_truncated/scenario.yaml": {
                        "content": content,
                        "sha256": hashlib.sha256(content.encode()).hexdigest(),
                    }
                },
            }
            self.valid = True

        def reserve_agent_window(self, seconds):
            events.append("reserve")

        def deploy(self, case):
            events.append("deploy")

        def inject(self, case):
            events.append("inject")

        def measure(self, case, phase):
            events.append(phase)
            self.evidence["phases"][phase] = {"impact": {"service_violation": phase == "incident"}}
            return [0.5 if phase == "incident" else 0] * 3

        def validate(self, baseline, incident, recovery=None):
            return ValidationReport(
                self.valid, (), 0, 0.5, 0 if recovery else None, None, None, None, None
            )

        def recover(self, case):
            events.append("recover")

        def teardown(self, case):
            events.append("teardown")

    backend = Backend()

    class Tools:
        inventory = "Public service context"

        def definitions(self):
            return [{"name": "request_metrics", "inputSchema": {"type": "object"}}]

        def call(self, name, arguments):
            assert name == "request_metrics"
            phase = arguments["phase"]
            return {
                "phase": phase,
                "allowed_miss_fraction": 0.05,
                "groups": {
                    "all": [{"requests": 10, "misses": 5 if phase == "incident" else 0}] * 3
                },
            }

    class Driver:
        failure = None

        def __init__(self, work, artifacts, **options):
            self.artifacts = artifacts
            self.timeout = options["timeout"]
            self.max_calls = options["max_calls"]
            self.metadata = {"driver": "fixture", "uses_model": False, "model": "fixture"}

        def preflight(self):
            events.append("preflight")

        def diagnose(self, public, endpoint):
            events.append("diagnose")
            logs = self.artifacts / "logs"
            logs.mkdir(parents=True)
            (logs / "events.jsonl").write_text("")
            references = []
            for phase in ("baseline", "incident"):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.settimeout(5)
                    connection.connect(str(endpoint))
                    message = {
                        "jsonrpc": "2.0",
                        "id": len(references) + 1,
                        "method": "tools/call",
                        "params": {"name": "request_metrics", "arguments": {"phase": phase}},
                    }
                    connection.sendall(json.dumps(message).encode() + b"\n")
                    with connection.makefile("rb") as response:
                        result = json.loads(response.readline())["result"]
                    references.append(json.loads(result["content"][0]["text"])["observation_id"])
            if self.failure is not None:
                raise self.failure("fixture failure")
            answer = FabricDiagnosis(
                True,
                ("iad-api large POST",),
                "iad-api",
                "premature shutdown",
                "The server closes before its complete response is sent.",
                tuple(references),
            )
            self.metadata["submission"] = asdict(answer)
            return answer

    class Judge:
        identity = {"model": "fixture", "uses_model": False}

        def complete(self, prompt, schema):
            assert events[-1] == "teardown"
            events.append("judge")
            return Completion(
                json.dumps(
                    {
                        key: {
                            "answer": "yes",
                            "reason": "Fixture verdict.",
                            "evidence": ["obs-0002"],
                        }
                        for key in schema["properties"]
                    }
                )
            )

    monkeypatch.setattr("graynet.execution.fabric.platform.system", lambda: "Linux")
    monkeypatch.setattr("graynet.execution.fabric.os.geteuid", lambda: 0)
    monkeypatch.setattr("graynet.execution.fabric.FABRIC_LOCK", tmp_path / "fabric.lock")
    monkeypatch.setattr("graynet.execution.fabric.create_backend", lambda case: backend)
    monkeypatch.setattr("graynet.execution.fabric.create_fabric_tools", lambda backend: Tools())
    monkeypatch.setattr("graynet.execution.fabric.FabricCodex", Driver)
    artifacts = RunArtifacts.create(case.case_id, "run-case", output=tmp_path / "run")

    def execute():
        return run_local_fabric(
            case,
            artifacts,
            judge=Judge(),
            model="fixture",
            effort="medium",
            timeout=30,
            max_calls=4,
            auth_file=tmp_path / "auth.json",
        )

    return execute, artifacts, events, backend, Driver


def test_local_fabric_runs_tools_judgment_and_atif_without_ssh(local_runtime):
    execute, artifacts, events, backend, driver = local_runtime
    result = execute()
    assert result["status"] == "valid" and result["agent_status"] == "completed"
    assert result["evaluation"]["status"] == "completed"
    assert events == [
        "preflight",
        "reserve",
        "deploy",
        "baseline",
        "inject",
        "incident",
        "diagnose",
        "recover",
        "recovery",
        "teardown",
        "judge",
    ]
    record = json.loads((artifacts.directory / "result.json").read_text())
    assert record["agent"]["execution"] == "local"
    trace = json.loads((artifacts.agent / "tools.json").read_text())
    assert [row["observation_id"] for row in trace] == ["obs-0001", "obs-0002"]
    Trajectory.model_validate(json.loads((artifacts.agent / "trajectory.json").read_text()))
    assert (artifacts.directory / "review/packet.json").is_file()
    with fabric_lock():
        pass


def test_invalid_local_case_skips_agent_and_judge_but_still_recovers(local_runtime):
    execute, artifacts, events, backend, driver = local_runtime
    backend.valid = False
    result = execute()
    assert result["status"] == "invalid" and result["agent_status"] == "not_run"
    assert result["evaluation"]["status"] == "not_run"
    assert "diagnose" not in events and "judge" not in events
    assert events[-3:] == ["recover", "recovery", "teardown"]


def test_local_preflight_failure_does_not_deploy(local_runtime, monkeypatch):
    execute, artifacts, events, backend, driver = local_runtime

    def failed_preflight(self):
        raise RuntimeError("evaluation login is unavailable")

    monkeypatch.setattr(driver, "preflight", failed_preflight)
    with pytest.raises(RuntimeError, match="login is unavailable"):
        execute()
    assert events == []
    with fabric_lock():
        pass


@pytest.mark.parametrize("system, user", [("Darwin", 0), ("Linux", 1000)])
def test_local_fabric_requires_a_privileged_linux_host(local_runtime, monkeypatch, system, user):
    execute, artifacts, events, backend, driver = local_runtime
    monkeypatch.setattr("graynet.execution.fabric.platform.system", lambda: system)
    monkeypatch.setattr("graynet.execution.fabric.os.geteuid", lambda: user)
    with pytest.raises(RuntimeError, match="root on a Linux Docker host"):
        execute()
    assert events == []


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_local_agent_failure_recovers_network_and_releases_lock(local_runtime, failure):
    execute, artifacts, events, backend, driver = local_runtime
    driver.failure = failure
    if failure is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            execute()
        assert (artifacts.evaluator / "evidence.json").is_file()
        assert (artifacts.agent / "tools.json").is_file()
    else:
        result = execute()
        assert result["agent_status"] == "error"
        assert result["evaluation"]["status"] == "not_run"
    assert "recover" in events and events[-1] == "teardown"
    assert "judge" not in events
    with fabric_lock():
        pass


def test_local_fabric_rejects_concurrent_deployment(tmp_path, monkeypatch):
    monkeypatch.setattr("graynet.execution.fabric.FABRIC_LOCK", tmp_path / "lock")
    with fabric_lock():
        with pytest.raises(RuntimeError, match="already using this machine"), fabric_lock():
            pytest.fail("A second deployment must not acquire the lock")
    with fabric_lock():
        pass

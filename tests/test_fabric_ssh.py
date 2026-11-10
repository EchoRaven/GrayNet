import json
import os
import shlex
from pathlib import Path

import pytest

from graynet.agents.fabric_codex import FabricCodex, fabric_answer_schema, parse_fabric_answer
from graynet.execution.fabric_ssh import FrameReader, send_frame, ssh_command


def test_frame_reader_preserves_following_frame_and_bounds_reads():
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        frames = FrameReader(reader)
        send_frame(writer, {"type": "ready"})
        send_frame(writer, {"type": "result"})
        assert frames.receive(1) == {"type": "ready"}
        assert frames.receive(1) == {"type": "result"}
        with pytest.raises(TimeoutError):
            frames.receive(0)
        send_frame(writer, {"type": "oversized"})
        with pytest.raises(ValueError, match="size limit"):
            frames.receive(1, maximum=10)


def test_fabric_answer_requires_exact_observation_ids():
    value = {
        "detected": True,
        "affected_traffic": None,
        "component": "leaf3",
        "mechanism": "packet_loss",
        "explanation": "The SYN stops at leaf3.",
        "evidence": ["obs-0002"],
    }
    assert parse_fabric_answer(value).evidence == ("obs-0002",)
    assert fabric_answer_schema(2)["properties"]["evidence"]["items"]["enum"] == [
        "obs-0001",
        "obs-0002",
    ]
    with pytest.raises(ValueError, match="bare observation IDs"):
        parse_fabric_answer(value | {"evidence": ["obs-0002: route"]})


def test_fabric_answer_accepts_empty_scope_as_unspecified():
    answer = parse_fabric_answer(
        {
            "detected": False,
            "affected_traffic": [],
            "component": None,
            "mechanism": None,
            "explanation": "The service met its requirement.",
            "evidence": ["obs-0001"],
        }
    )
    assert answer.affected_traffic is None


def test_ssh_command_checks_host_and_keeps_credentials_local():
    command = ssh_command(
        "lab",
        Path("/srv/test checkout"),
        "host.example",
        Path("cases/fabric_control"),
        "abc123",
        120,
        32,
    )
    assert command[-2] == "lab"
    assert "StrictHostKeyChecking=yes" in command
    assert "ForwardAgent=no" in command
    assert "ClearAllForwardings=yes" in command
    assert "cd '/srv/test checkout'" in command[-1]
    assert "CODEX_HOME" not in command[-1]
    with pytest.raises(ValueError, match="host name or alias"):
        ssh_command("-F", Path("/root/graynet"), "host", Path("cases/control"), "abc123", 120, 32)


def test_local_fabric_preflight_accepts_only_evaluation_oauth_and_scrubs_environment(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    account = tmp_path / "accounts" / "evaluation"
    account.mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("GRAYNET_AUTH_FILE", str(account / "auth.json"))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_DECISIONS_API_KEY", "test")
    monkeypatch.setenv("OPENAI_BASE_URL", "test")
    monkeypatch.setattr(
        "graynet.runtime.local_codex.shutil.which",
        lambda name: "/usr/bin/true" if name == "codex" else None,
    )
    calls = []

    def run(command, **kwargs):
        from subprocess import CompletedProcess

        calls.append(kwargs["env"])
        output = "Logged in using ChatGPT" if command[-1] == "status" else "codex-test"
        return CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr("graynet.runtime.local_codex.subprocess.run", run)
    driver = FabricCodex(work, tmp_path, model=None, effort=None, timeout=120, max_calls=16)
    with pytest.raises(RuntimeError, match="evaluation login is unavailable"):
        driver.preflight()
    assert calls == []
    (account / "auth.json").write_text(
        json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "fixture"}})
    )
    driver.preflight()
    assert len(calls) == 2
    assert calls[0]["CODEX_HOME"] == str(account)
    assert set(calls[0]) == {"HOME", "CODEX_HOME", "PATH", "LANG", "TMPDIR"}


def test_ssh_command_accepts_custom_python_and_output_locations():
    command = ssh_command(
        "research-lab",
        Path("/srv/checkout with spaces"),
        "lab.example.org",
        Path("cases/fabric_control"),
        "abc123",
        120,
        32,
        lab_python="/opt/evaluation runtime/bin/python",
        output_root=Path("/srv/experiment records"),
    )
    worker = shlex.split(command[-1].split(" && exec ", 1)[1])
    assert worker[worker.index("sudo") + 1 : worker.index("-m")] == [
        "-n",
        "--",
        "/opt/evaluation runtime/bin/python",
    ]
    assert worker[-2:] == ["--output-root", "/srv/experiment records"]


@pytest.mark.parametrize(
    "options, message",
    [
        ({"lab_python": ""}, "lab-python"),
        ({"lab_python": "-c"}, "lab-python"),
        ({"output_root": Path("relative/results")}, "lab-output-root"),
    ],
)
def test_ssh_command_rejects_invalid_runtime_locations(options, message):
    with pytest.raises(ValueError, match=message):
        ssh_command(
            "lab",
            Path("/srv/graynet"),
            "host",
            Path("cases/control"),
            "abc123",
            120,
            32,
            **options,
        )

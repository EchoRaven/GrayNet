import json
import subprocess
from pathlib import Path

import pytest

from graynet.evaluation.codex_model import LocalCodexJudgmentModel
from graynet.runtime.auth import resolve_auth_file
from graynet.runtime.codex import CodexRuntimeError
from graynet.runtime.local_codex import LocalCodexRuntime, prepare_local_codex


def test_auth_selection_does_not_use_the_default_account(tmp_path, monkeypatch):
    default_account = tmp_path / "default-account"
    default_account.mkdir()
    (default_account / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(default_account))
    monkeypatch.delenv("GRAYNET_AUTH_FILE", raising=False)
    with pytest.raises(ValueError, match="GRAYNET_AUTH_FILE"):
        resolve_auth_file()


def test_explicit_auth_file_takes_precedence_over_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAYNET_AUTH_FILE", str(tmp_path / "other" / "auth.json"))
    selected = tmp_path / "selected" / "auth.json"
    assert resolve_auth_file(selected) == selected


def test_auth_environment_expands_the_configured_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GRAYNET_AUTH_FILE", "~/accounts/research/auth.json")
    assert resolve_auth_file() == tmp_path / "accounts/research/auth.json"


@pytest.mark.parametrize(
    "record",
    [
        {"auth_mode": "apikey", "OPENAI_API_KEY": "fixture"},
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": "fixture",
            "tokens": {"access_token": "fixture"},
        },
        {"auth_mode": "chatgpt", "tokens": {}},
    ],
)
def test_configured_local_account_still_requires_oauth(tmp_path, monkeypatch, record):
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps(record))
    monkeypatch.setattr(
        "graynet.runtime.local_codex.shutil.which",
        lambda name: "/usr/bin/false" if name == "codex" else None,
    )
    with pytest.raises(CodexRuntimeError, match="evaluation login is unavailable"):
        prepare_local_codex(tmp_path / "work", auth)


def test_judge_keeps_the_selected_account_after_preflight(tmp_path, monkeypatch):
    selected = tmp_path / "selected/auth.json"
    monkeypatch.setenv("GRAYNET_AUTH_FILE", str(selected))
    accounts = []

    def prepare(work, auth_file):
        accounts.append(auth_file)
        return LocalCodexRuntime("fixture-codex", {}, "fixture-version")

    def complete(command, **kwargs):
        answer = Path(command[command.index("--output-last-message") + 1])
        answer.write_text('{"correct":true}')
        kwargs["stdout"].write(
            json.dumps({"type": "turn.completed", "usage": {"output_tokens": 1}}) + "\n"
        )
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("graynet.evaluation.codex_model.prepare_local_codex", prepare)
    monkeypatch.setattr("graynet.evaluation.codex_model.subprocess.run", complete)
    judge = LocalCodexJudgmentModel(model="fixture", effort="medium")
    judge.preflight()
    monkeypatch.setenv("GRAYNET_AUTH_FILE", str(tmp_path / "other/auth.json"))
    result = judge.complete("Evaluate the fixture.", {"type": "object"})
    assert json.loads(result.text) == {"correct": True}
    assert accounts == [selected, selected]
    assert str(selected) not in json.dumps(result.metadata)


@pytest.mark.parametrize("linked_account", [True, False])
def test_explicit_auth_selection_preserves_symlink_rejection(tmp_path, monkeypatch, linked_account):
    account = tmp_path / "account"
    account.mkdir()
    auth = account / "auth.json"
    auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "fixture"}}))
    if linked_account:
        alias = tmp_path / "alias"
        alias.symlink_to(account, target_is_directory=True)
        selected = alias / "auth.json"
    else:
        alias = tmp_path / "alias"
        alias.mkdir()
        selected = alias / "auth.json"
        selected.symlink_to(auth)

    monkeypatch.setattr(
        "graynet.runtime.local_codex.shutil.which",
        lambda name: "/usr/bin/false" if name == "codex" else None,
    )
    monkeypatch.setattr(
        "graynet.runtime.local_codex.subprocess.run",
        lambda *args, **kwargs: pytest.fail("a symlink must fail before invoking the CLI"),
    )
    with pytest.raises(CodexRuntimeError, match="evaluation login is unavailable"):
        prepare_local_codex(tmp_path / "work", selected)

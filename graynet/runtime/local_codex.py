"""Local Codex CLI policy shared by the fabric investigator and judge."""

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from graynet.runtime.auth import resolve_auth_file
from graynet.runtime.codex import CodexRuntimeError

DISABLED_FEATURES = (
    "shell_tool",
    "shell_snapshot",
    "view_image",
    "apps",
    "plugins",
    "hooks",
    "browser_use",
    "computer_use",
    "multi_agent",
    "multi_agent_v2",
    "memories",
    "js_repl",
    "image_generation",
    "daemon_auto_start",
)


@dataclass(frozen=True)
class LocalCodexRuntime:
    """A checked CLI and a clean environment for a single local workspace."""

    executable: str
    env: dict[str, str]
    cli_version: str

    def command(
        self,
        schema: Path,
        output: Path,
        *,
        model: str | None,
        effort: str | None,
        mcp: dict | None = None,
    ) -> list[str]:
        """Build a structured, isolated invocation with only the supplied tools."""
        config = {
            "forced_login_method": "chatgpt",
            "cli_auth_credentials_store": "file",
            "web_search": "disabled",
            "project_doc_max_bytes": 0,
        }
        if mcp is not None:
            config.update({f"mcp_servers.network.{key}": value for key, value in mcp.items()})
        if effort is not None:
            config["model_reasoning_effort"] = effort
        command = [
            self.executable,
            "--ask-for-approval",
            "never",
            "exec",
            "--json",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--color",
            "never",
            "--output-schema",
            str(schema),
            "--output-last-message",
            str(output),
        ]
        if model is not None:
            command.extend(["--model", model])
        for key, value in config.items():
            command.extend(["-c", f"{key}={json.dumps(value)}"])
        for flag in DISABLED_FEATURES:
            command.extend(["--disable", flag])
        return [*command, "-"]


def prepare_local_codex(work: Path, auth_file: Path | None = None) -> LocalCodexRuntime:
    """Check evaluation OAuth and whitelist the subprocess environment."""
    executable = shutil.which("codex")
    if executable is None:
        raise CodexRuntimeError("the local Codex CLI is unavailable")
    try:
        auth = resolve_auth_file(auth_file)
        account = auth.parent
        if auth.name != "auth.json" or account.is_symlink() or auth.is_symlink():
            raise ValueError("expected an auth.json file in a real account directory")
        record = json.loads(auth.read_text(encoding="utf-8"))
        if (
            not isinstance(record, dict)
            or record.get("auth_mode") != "chatgpt"
            or record.get("OPENAI_API_KEY")
            or not isinstance(record.get("tokens"), dict)
            or not record["tokens"].get("access_token")
        ):
            raise ValueError("expected an OAuth login")
    except (OSError, ValueError) as exc:
        raise CodexRuntimeError(
            "the local Codex evaluation login is unavailable; set --auth-file or "
            "GRAYNET_AUTH_FILE to a ChatGPT OAuth auth.json file"
        ) from exc

    binary_dir = work / "bin"
    binary_dir.mkdir()
    if host := shutil.which("codex-code-mode-host"):
        (binary_dir / "codex-code-mode-host").symlink_to(Path(host).resolve(strict=True))
    env = {
        "HOME": str(work),
        "CODEX_HOME": str(account),
        "PATH": f"{binary_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "TMPDIR": str(work),
    }
    status = subprocess.run(
        [
            executable,
            "-c",
            'forced_login_method="chatgpt"',
            "-c",
            'cli_auth_credentials_store="file"',
            "login",
            "status",
        ],
        cwd=work,
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if status.returncode != 0 or "Logged in using ChatGPT" not in status.stdout + status.stderr:
        raise CodexRuntimeError("the local Codex evaluation login is unavailable")
    version = subprocess.run(
        [executable, "--version"],
        cwd=work,
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    return LocalCodexRuntime(executable, env, version.stdout.strip())

"""Claude Code process policy: one bounded `claude -p` turn in a disposable container.

Mirrors the Codex runtime: an internal Docker network, a CONNECT-only egress proxy
limited to the Anthropic API, a read-only non-root container, and evaluator-owned
MCP tools reached through a Unix socket. Contains no case, network, or scoring logic.

Credentials: the host's Claude Code OAuth file is read on the host side and only the
short-lived access token is passed to the container (as an environment file), never
the refresh token. The container therefore cannot rotate the host's login.
"""

import json
import os
import random
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from graynet.runtime.codex import (
    CodexRuntimeError,
    SessionBroker,
    SessionError,
    SessionInterrupted,
    SessionOutput,
)
from graynet.runtime.commands import run_process

CLAUDE_PROVIDER_HOSTS = ("api.anthropic.com",)
DEFAULT_CLAUDE_IMAGE = "graynet-claude:0.1"
TOKEN_MARGIN_SECONDS = 300


class ClaudeRuntimeError(CodexRuntimeError):
    """The Claude Code runtime failed before it produced a usable completion."""


def load_access_token(auth_file: Path, needed_seconds: int) -> str:
    """Return a host OAuth access token or an API key that outlives the session."""
    if auth_file.is_symlink() or not auth_file.is_file():
        raise ClaudeRuntimeError("Claude runtime needs a regular credentials file")
    data = json.loads(auth_file.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("ANTHROPIC_API_KEY"), str):
        return "apikey:" + data["ANTHROPIC_API_KEY"]
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(oauth, dict) or not isinstance(oauth.get("accessToken"), str):
        raise ClaudeRuntimeError("Claude credentials file has no OAuth access token")
    remaining = oauth.get("expiresAt", 0) / 1000 - time.time()
    if remaining < needed_seconds + TOKEN_MARGIN_SECONDS:
        raise ClaudeRuntimeError(
            f"Claude access token expires in {remaining:.0f}s; refresh the host login first"
        )
    return oauth["accessToken"]


def parse_stream(stdout: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    return events, result


def usage_summary(result: dict[str, Any] | None) -> dict[str, Any]:
    usage = (result or {}).get("usage") or {}
    model_usage = (result or {}).get("modelUsage") or {}
    return {
        "input_tokens": usage.get("input_tokens"),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
        "cached_input_tokens": usage.get("cache_read_input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "total_input_tokens": sum(
            (m.get("inputTokens") or 0)
            + (m.get("cacheReadInputTokens") or 0)
            + (m.get("cacheCreationInputTokens") or 0)
            for m in model_usage.values()
        )
        if model_usage
        else None,
        "models": sorted(model_usage),
        "num_turns": (result or {}).get("num_turns"),
        "list_cost_usd": (result or {}).get("total_cost_usd"),
    }


def mcp_config() -> dict[str, Any]:
    return {
        "mcpServers": {
            "network": {
                "type": "stdio",
                "command": "python3",
                "args": ["-I", "/opt/agent/mcp_stdio.py", "/run/graynet/tools.sock"],
            }
        }
    }


def claude_arguments(model: str | None, effort: str | None, *, network_tools: bool) -> list[str]:
    args = [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--tools",
        "",
        "--json-schema-file",
        "/workspace/diagnosis.schema.json",
    ]
    if network_tools:
        args += [
            "--mcp-config",
            "/workspace/mcp.json",
            "--allowedTools",
            "mcp__network",
        ]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    return args


def verify_isolation(info: dict[str, Any], network: str) -> dict[str, Any]:
    config, host = info["Config"], info["HostConfig"]
    networks = list(info["NetworkSettings"]["Networks"])
    mounts = {mount["Destination"]: mount["RW"] for mount in info["Mounts"]}
    readonly = {"/workspace", "/run/graynet"}
    writable = {"/tmp", "/scratch", "/home/agent"}
    valid = (
        config["User"] == "1000:1000"
        and host["ReadonlyRootfs"]
        and not host["Privileged"]
        and "ALL" in (host["CapDrop"] or [])
        and networks == [network]
        and any(option.startswith("no-new-privileges") for option in host["SecurityOpt"] or [])
        and readonly.issubset(mounts)
        and all(not mounts[path] for path in readonly)
        and set(mounts).issubset(readonly | writable)
    )
    if not valid:
        raise ClaudeRuntimeError("agent container does not satisfy the required isolation policy")
    return {
        "user": config["User"],
        "read_only_root": host["ReadonlyRootfs"],
        "privileged": host["Privileged"],
        "cap_drop": host["CapDrop"],
        "security_options": host["SecurityOpt"],
        "networks": networks,
        "mounts": [{"destination": key, "writable": value} for key, value in mounts.items()],
    }


def isolated_claude_command(
    name: str,
    network: str,
    public: Path,
    broker: Path,
    env_file: Path,
    image: str,
    arguments: list[str],
) -> list[str]:
    return [
        "docker",
        "run",
        "--rm",
        "-i",
        "--name",
        name,
        "--network",
        network,
        "--user",
        "1000:1000",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "256",
        "--memory",
        "2g",
        "--cpus",
        "2",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,mode=1777,size=256m",
        "--tmpfs",
        "/scratch:rw,nosuid,nodev,uid=1000,gid=1000,size=64m",
        "--tmpfs",
        "/home/agent:rw,nosuid,nodev,uid=1000,gid=1000,size=256m",
        "--mount",
        f"type=bind,src={public},dst=/workspace,readonly",
        "--mount",
        f"type=bind,src={broker},dst=/run/graynet,readonly",
        "--env-file",
        str(env_file),
        "-e",
        "HTTPS_PROXY=http://provider-proxy:8080",
        "-e",
        "HTTP_PROXY=http://provider-proxy:8080",
        "-e",
        "NO_PROXY=localhost,127.0.0.1,::1",
        image,
        *arguments,
    ]


class IsolatedClaudeSession:
    """One bounded Claude Code turn, with optional evaluator-owned tools."""

    def __init__(
        self,
        *,
        image: str,
        model: str | None,
        effort: str | None,
        auth_file: Path,
        timeout_seconds: int,
        role: str = "agent",
        broker: SessionBroker | None = None,
    ):
        if role not in ("agent", "judge") or type(timeout_seconds) is not int or timeout_seconds < 1:
            raise ValueError("session needs an agent or judge role and a positive deadline")
        self.image, self.model, self.effort = image, model, effort
        self.auth_file = auth_file
        self.timeout_seconds, self.role, self.broker = timeout_seconds, role, broker

    def run(
        self, prompt: str, schema: dict[str, Any], *, files: dict[str, str] | None = None
    ) -> SessionOutput:
        suffix = uuid.uuid4().hex[:12]
        name, network, proxy = (
            f"graynet-{self.role}-{suffix}",
            f"graynet-{self.role}-net-{suffix}",
            f"graynet-{self.role}-provider-{suffix}",
        )
        started = time.monotonic()
        stdout = stderr = proxy_log = ""
        error = None
        interrupted = False
        process = None
        created_network = created_proxy = False
        cleanup_errors: list[str] = []
        metadata: dict[str, Any] = {
            "status": "starting",
            "container_name": name,
            "provider_hosts": CLAUDE_PROVIDER_HOSTS,
        }

        def cleanup(label, action):
            try:
                result = action()
                if result is not None and result.returncode != 0:
                    if (
                        "No such container" not in result.stderr
                        and "not found" not in result.stderr
                    ):
                        raise RuntimeError(f"command exited with status {result.returncode}")
            except Exception as exc:
                cleanup_errors.append(f"{label}: {type(exc).__name__}: {exc}")

        with tempfile.TemporaryDirectory(prefix=f"graynet-{self.role}-") as temporary:
            root = Path(temporary)
            root.chmod(0o755)
            public, endpoint = root / "public", root / "broker"
            public.mkdir(mode=0o755)
            endpoint.mkdir(mode=0o755)
            (public / "diagnosis.schema.json").write_text(json.dumps(schema), encoding="utf-8")
            (public / "mcp.json").write_text(json.dumps(mcp_config()), encoding="utf-8")
            for filename, contents in (files or {}).items():
                if Path(filename).name != filename or filename in (
                    "mcp.json",
                    "diagnosis.schema.json",
                ):
                    raise ValueError("session inputs must be separate workspace filenames")
                (public / filename).write_text(contents, encoding="utf-8")
            secret = root / "secret"
            secret.mkdir(mode=0o700)
            env_file = secret / "claude.env"
            try:
                token = load_access_token(self.auth_file, self.timeout_seconds)
                env_file.write_text(
                    (
                        f"ANTHROPIC_API_KEY={token[len('apikey:'):]}\n"
                        if token.startswith("apikey:")
                        else f"CLAUDE_CODE_OAUTH_TOKEN={token}\n"
                    ),
                    encoding="utf-8",
                )
                env_file.chmod(0o600)
                if self.broker is not None:
                    self.broker.start(endpoint / "tools.sock")
                created_network = True
                # Explicit subnet: hosts with exhausted default pools cannot allocate one.
                base = os.environ.get("GRAYNET_AGENT_SUBNET_PREFIX", "10.213")
                run_process(
                    [
                        "docker", "network", "create", "--internal",
                        "--subnet", f"{base}.{random.randrange(1, 255)}.0/24", network,
                    ],
                    timeout=15,
                )
                created_proxy = True
                run_process(
                    [
                        "docker",
                        "run",
                        "-d",
                        "--name",
                        proxy,
                        "--network",
                        "bridge",
                        "--read-only",
                        "--cap-drop",
                        "ALL",
                        "--security-opt",
                        "no-new-privileges",
                        "--pids-limit",
                        "64",
                        "--memory",
                        "128m",
                        "--cpus",
                        "0.5",
                        "-e",
                        f"GRAYNET_PROVIDER_HOSTS={','.join(CLAUDE_PROVIDER_HOSTS)}",
                        "--entrypoint",
                        "python3",
                        self.image,
                        "-I",
                        "/opt/agent/egress_proxy.py",
                    ],
                    timeout=20,
                )
                run_process(
                    ["docker", "network", "connect", "--alias", "provider-proxy", network, proxy],
                    timeout=15,
                )
                arguments = claude_arguments(
                    self.model, self.effort, network_tools=self.broker is not None
                )
                process = subprocess.Popen(
                    isolated_claude_command(
                        name, network, public, endpoint, env_file, self.image, arguments
                    ),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                deadline = time.monotonic() + self.timeout_seconds
                if self.broker is not None:
                    self.broker.deadline = deadline
                for _ in range(50):
                    inspection = run_process(["docker", "inspect", name], timeout=5, check=False)
                    if inspection.returncode == 0 and inspection.stdout.strip():
                        metadata["isolation"] = verify_isolation(
                            json.loads(inspection.stdout)[0], network
                        )
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError("model startup deadline exceeded")
                    time.sleep(0.1)
                else:
                    raise ClaudeRuntimeError("could not verify the model container's isolation")
                # The token file is no longer needed once the container has started.
                env_file.unlink(missing_ok=True)
                metadata["status"] = "running"
                stdout, stderr = process.communicate(
                    prompt, timeout=max(0.01, deadline - time.monotonic())
                )
                metadata["exit_code"] = process.returncode
                if process.returncode != 0:
                    raise ClaudeRuntimeError(f"Claude Code exited with status {process.returncode}")
                metadata["status"] = "completed"
            except (Exception, KeyboardInterrupt) as exc:
                if isinstance(exc, KeyboardInterrupt):
                    interrupted = True
                    metadata["status"] = "interrupted"
                elif isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
                    metadata["status"] = "timeout"
                    error = f"Claude Code exceeded its {self.timeout_seconds}-second deadline"
                else:
                    metadata["status"] = "error"
                    error = f"{type(exc).__name__}: {exc}"
            finally:
                env_file.unlink(missing_ok=True)
                cleanup(
                    "model container",
                    lambda: run_process(["docker", "rm", "-f", name], timeout=15, check=False),
                )
                if process is not None:
                    if process.poll() is None:
                        cleanup("model process", lambda: process.kill())
                    if not stdout:
                        try:
                            stdout, stderr = process.communicate(timeout=15)
                        except Exception as exc:
                            cleanup_errors.append(f"partial output: {type(exc).__name__}: {exc}")
                if self.broker is not None:
                    cleanup("tool broker", self.broker.close)
                if created_proxy:
                    try:
                        logs = run_process(["docker", "logs", proxy], timeout=10, check=False)
                        proxy_log = logs.stdout + logs.stderr
                    except Exception as exc:
                        metadata["proxy_log_error"] = f"{type(exc).__name__}: {exc}"
                    cleanup(
                        "provider proxy",
                        lambda: run_process(["docker", "rm", "-f", proxy], timeout=15, check=False),
                    )
                if created_network:
                    cleanup(
                        "private network",
                        lambda: run_process(
                            ["docker", "network", "rm", network], timeout=15, check=False
                        ),
                    )
        metadata.update(duration_seconds=time.monotonic() - started, cleanup_errors=cleanup_errors)
        output = SessionOutput(stdout, stderr, proxy_log, metadata)
        if interrupted:
            raise SessionInterrupted(output)
        if cleanup_errors:
            error = (error + "; " if error else "") + "model resource cleanup failed"
            metadata["status"] = "error"
        if error is not None:
            raise SessionError(error, output)
        return output


def preflight_claude(image: str, auth_file: Path) -> dict[str, Any]:
    load_access_token(auth_file, 0)
    info = json.loads(run_process(["docker", "image", "inspect", image], timeout=15).stdout)[0]
    version = run_process(
        ["docker", "run", "--rm", "--network", "none", "--entrypoint", "claude", info["Id"], "--version"],
        timeout=30,
    ).stdout.strip()
    return {"image_id": info["Id"], "cli_version": version}

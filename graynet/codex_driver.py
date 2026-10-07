"""Codex CLI adapter with a disposable container and evaluator-side MCP tools."""

from dataclasses import asdict
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid
from typing import Any, Callable

from graynet.containerlab import _command
from graynet.scoring import Diagnosis
from graynet.tools import MANAGED_INTERFACES, NetworkTools, ToolBroker, tool_definitions
from graynet.trajectory import save_trajectory
from graynet.integrity import MECHANISMS, audit_evidence, audit_observations

COMPONENT_LABELS = [*MANAGED_INTERFACES, *[
    f"{node}:{interface}" for node, interfaces in MANAGED_INTERFACES.items() for interface in interfaces
]]
MECHANISM_LABELS = list(MECHANISMS)

DIAGNOSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "detected": {"type": "boolean"},
        "component": {"type": ["string", "null"], "enum": [*COMPONENT_LABELS, None],
                      "description": "Choose the managed node or interface where the problem is located, without extra prose."},
        "mechanism": {"type": ["string", "null"], "enum": [*MECHANISM_LABELS, None],
                      "description": "Choose a fault category; explain the detailed cause in explanation."},
        "explanation": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"},
                     "description": "Cite unique observation_id values (obs-0001 etc.) from successful network tools, not inventory or invented observations."},
    },
    "required": ["detected", "component", "mechanism", "explanation", "evidence"],
    "additionalProperties": False,
}


class CodexAgentError(RuntimeError):
    pass


def diagnosis_schema(components: list[str]) -> dict[str, Any]:
    schema = deepcopy(DIAGNOSIS_SCHEMA)
    schema["properties"]["component"]["enum"] = [*components, None]
    return schema


def parse_diagnosis(text: str, schema: dict[str, Any] = DIAGNOSIS_SCHEMA) -> Diagnosis:
    try:
        value = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise CodexAgentError("Codex did not submit valid diagnosis JSON") from exc
    if not isinstance(value, dict) or set(value) != set(schema["required"]):
        raise CodexAgentError("Codex diagnosis has missing or unexpected fields")
    if type(value["detected"]) is not bool:
        raise CodexAgentError("detected must be a boolean")
    for field in ("component", "mechanism"):
        label = value[field]
        if label is not None and (not isinstance(label, str) or not label.strip()):
            raise CodexAgentError(f"{field} must be a nonempty string or null")
        if value["detected"] != (label is not None):
            raise CodexAgentError("a detected incident needs component and mechanism; a healthy answer needs null labels")
        if label not in schema["properties"][field]["enum"]:
            raise CodexAgentError(f"{field} is not in the public answer vocabulary")
    if not isinstance(value["explanation"], str) or not value["explanation"].strip():
        raise CodexAgentError("diagnosis must explain its conclusion")
    evidence = value["evidence"]
    if not isinstance(evidence, list) or not evidence or any(not isinstance(item, str) or not item.strip() for item in evidence):
        raise CodexAgentError("diagnosis must include observed evidence")
    return Diagnosis(value["detected"], value["component"], value["mechanism"], value["explanation"], tuple(evidence))


def parse_events(stdout: str) -> tuple[list[dict[str, Any]], dict[str, int | None]]:
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    usage_events = [event["usage"] for event in events if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict)]
    usage = {}
    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
        values = [value[key] for value in usage_events if type(value.get(key)) is int and value[key] >= 0]
        usage[key] = sum(values) if usage_events and len(values) == len(usage_events) else None
    return events, usage


def codex_config(model: str | None, effort: str | None) -> str:
    # A fresh config prevents user hooks, MCP servers, plugins, memories, and
    # project history from entering an evaluated episode.
    lines = [
        'approval_policy = "never"', 'sandbox_mode = "read-only"', 'web_search = "disabled"',
        'cli_auth_credentials_store = "file"', 'history.persistence = "none"',
        '[features]', 'shell_tool = false', 'unified_exec = false', 'multi_agent = false',
        'apps = false', 'plugins = false', 'memories = false', 'hooks = false',
        'shell_snapshot = false', 'skill_mcp_dependency_install = false',
        '[mcp_servers.network]', 'command = "python3"',
        'args = ["-I", "/opt/agent/mcp_stdio.py", "/run/graynet/tools.sock"]',
        'required = true', 'startup_timeout_sec = 10', 'tool_timeout_sec = 25',
        'default_tools_approval_mode = "auto"',
    ]
    overrides = []
    if model:
        overrides.append(f"model = {json.dumps(model)}")
    if effort:
        overrides.append(f"model_reasoning_effort = {json.dumps(effort)}")
    return "\n".join(overrides + lines) + "\n"


def verify_isolation(info: dict[str, Any], network: str) -> dict[str, Any]:
    config, host = info["Config"], info["HostConfig"]
    networks = list(info["NetworkSettings"]["Networks"])
    mounts = {mount["Destination"]: mount["RW"] for mount in info["Mounts"]}
    readonly = {"/workspace", "/run/graynet", "/run/codex-auth.json"}
    writable = {"/tmp", "/scratch", "/home/agent/.codex"}
    valid = (
        config["User"] == "1000:1000" and host["ReadonlyRootfs"] and not host["Privileged"]
        and "ALL" in (host["CapDrop"] or []) and networks == [network]
        and any(option.startswith("no-new-privileges") for option in host["SecurityOpt"] or [])
        and readonly.issubset(mounts) and all(not mounts[path] for path in readonly)
        and set(mounts).issubset(readonly | writable)
    )
    if not valid:
        raise CodexAgentError("agent container does not satisfy the required isolation policy")
    return {"user": config["User"], "read_only_root": host["ReadonlyRootfs"], "privileged": host["Privileged"],
            "cap_drop": host["CapDrop"], "security_options": host["SecurityOpt"], "networks": networks,
            "mounts": [{"destination": key, "writable": value} for key, value in mounts.items()]}


class CodexDriver:
    def __init__(
        self, tools: NetworkTools, *, auth_file: Path, artifacts: Path,
        model: str | None = None, effort: str | None = None,
        timeout_seconds: int = 300, max_tool_calls: int = 64,
        image: str = "graynet-codex:0.1",
        runtime_context: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        if type(timeout_seconds) is not int or timeout_seconds < 1 or type(max_tool_calls) is not int or max_tool_calls < 1:
            raise ValueError("agent time and tool budgets must be positive integers")
        self.tools = tools
        self.schema = diagnosis_schema(tools.policy.components)
        self.auth_file = auth_file
        self.artifacts = artifacts
        self.model = model
        self.effort = effort
        self.timeout_seconds = timeout_seconds
        self.max_tool_calls = max_tool_calls
        self.image = image
        self.runtime_context = runtime_context
        self.trace: list[dict[str, Any]] = []
        self.metadata: dict[str, Any] = {"driver": "codex", "model": model, "reasoning_effort": effort,
            "timeout_seconds": timeout_seconds, "max_tool_calls": max_tool_calls, "estimated_cost_usd": None,
            "tool_definitions": [{"type": "function", "function": {
                "name": definition["name"], "description": definition["description"], "parameters": definition["inputSchema"],
            }} for definition in tool_definitions(tools.policy)],
            "answer_schema_sha256": hashlib.sha256(json.dumps(self.schema, sort_keys=True).encode()).hexdigest()}
        self.metadata["tool_definitions_sha256"] = hashlib.sha256(json.dumps(self.metadata["tool_definitions"], sort_keys=True).encode()).hexdigest()

    def preflight(self) -> None:
        if self.auth_file.is_symlink() or not self.auth_file.is_file():
            raise CodexAgentError("provide a regular Codex auth.json file (or log in with Codex first)")
        # Inspect mode only; never log credentials or place them on argv.
        auth = json.loads(self.auth_file.read_text(encoding="utf-8"))
        if not isinstance(auth, dict) or not (auth.get("tokens") or auth.get("OPENAI_API_KEY")):
            raise CodexAgentError("Codex auth file does not contain supported credentials")
        self.provider_hosts = ("api.openai.com",) if auth.get("OPENAI_API_KEY") else ("chatgpt.com", "auth.openai.com")
        info = json.loads(_command(["docker", "image", "inspect", self.image], timeout=15).stdout)[0]
        self.metadata["image_id"] = info["Id"]
        self.metadata["codex_version"] = _command([
            "docker", "run", "--rm", "--network", "none", "--entrypoint", "codex", self.image, "--version",
        ], timeout=20).stdout.strip()
        with tempfile.TemporaryDirectory(prefix="graynet-preflight-") as temporary:
            root = Path(temporary)
            public, empty = root / "public", root / "broker"
            public.mkdir(mode=0o755)
            empty.mkdir(mode=0o755)
            (public / "config.toml").write_text(codex_config(None, None), encoding="utf-8")
            auth_copy = root / "auth.json"
            shutil.copyfile(self.auth_file, auth_copy)
            auth_copy.chmod(0o644)
            name = "graynet-preflight-" + uuid.uuid4().hex[:12]
            args = self._docker_args(name, "bridge", public, empty, auth_copy, use_proxy=False)
            index = args.index(self.image)
            # This is account/model discovery, not an evaluated agent; there is
            # no model turn, shell execution, lab access, or diagnostic endpoint.
            args = args[:index]
            try:
                catalog = json.loads(_command([*args, self.image, "--list-models"], timeout=40).stdout)
            finally:
                _command(["docker", "rm", "-f", name], timeout=15, check=False)
        models = catalog.get("data", [])
        selected = next((entry for entry in models if entry.get("model") == self.model), None) if self.model else next(
            (entry for entry in models if entry.get("isDefault")), None)
        if selected is None:
            available = ", ".join(str(entry.get("model")) for entry in models)
            raise CodexAgentError(f"requested model is not in this CLI account's catalog; available: {available}")
        self.model = selected["model"]
        if self.effort is None:
            self.effort = selected.get("defaultReasoningEffort")
        supported = {entry.get("reasoningEffort") for entry in selected.get("supportedReasoningEfforts", [])}
        if supported and self.effort not in supported:
            raise CodexAgentError("requested reasoning effort is not supported by this model")
        self.metadata.update(model=self.model, reasoning_effort=self.effort, model_catalog=models)

    def _docker_args(self, name: str, network: str, public: Path, broker: Path, auth: Path, *, use_proxy: bool = True) -> list[str]:
        return [
            "docker", "run", "--rm", "-i", "--name", name,
            "--network", network, "--user", "1000:1000", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "128", "--memory", "2g", "--cpus", "2",
            "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777,size=256m",
            "--tmpfs", "/scratch:rw,nosuid,nodev,uid=1000,gid=1000,size=64m",
            "--tmpfs", "/home/agent/.codex:rw,nosuid,nodev,uid=1000,gid=1000,size=128m",
            "--mount", f"type=bind,src={public},dst=/workspace,readonly",
            "--mount", f"type=bind,src={broker},dst=/run/graynet,readonly",
            "--mount", f"type=bind,src={auth},dst=/run/codex-auth.json,readonly",
            *(["-e", "HTTPS_PROXY=http://provider-proxy:8080", "-e", "HTTP_PROXY=http://provider-proxy:8080",
               "-e", "NO_PROXY=localhost,127.0.0.1,::1"] if use_proxy else []),
            self.image, "exec", "--json", "--ephemeral", "--ignore-rules", "--skip-git-repo-check",
            "--output-schema", "/workspace/diagnosis.schema.json", "--color", "never", "-",
        ]

    def diagnose(self, incident: str) -> Diagnosis:
        if self.runtime_context is not None:
            self.metadata.update(self.runtime_context())
        if "image_id" not in self.metadata:
            self.preflight()
        self.artifacts.mkdir(parents=True, exist_ok=True)
        inputs, logs = self.artifacts / "input", self.artifacts / "logs"
        inputs.mkdir(exist_ok=True)
        logs.mkdir(exist_ok=True)
        suffix = uuid.uuid4().hex[:12]
        name, network, proxy = (f"graynet-agent-{suffix}", f"graynet-agent-net-{suffix}", f"graynet-provider-{suffix}")
        broker = ToolBroker(self.tools, max_calls=self.max_tool_calls, timeout_seconds=self.timeout_seconds + 30)
        started = time.monotonic()
        stdout = stderr = ""
        process = None
        created_network = created_proxy = False
        self.metadata.update(status="starting", container_name=name, provider_hosts=self.provider_hosts)
        with tempfile.TemporaryDirectory(prefix="graynet-agent-") as temporary:
            root = Path(temporary)
            public, socket_dir = root / "public", root / "broker"
            public.mkdir(mode=0o755)
            socket_dir.mkdir(mode=0o755)
            (public / "config.toml").write_text(codex_config(self.model, self.effort), encoding="utf-8")
            (public / "diagnosis.schema.json").write_text(json.dumps(self.schema), encoding="utf-8")
            (public / "incident.md").write_text(incident, encoding="utf-8")
            (public / "environment.md").write_text(self.tools.inventory, encoding="utf-8")
            auth = root / "auth.json"
            shutil.copyfile(self.auth_file, auth)
            auth.chmod(0o644)  # Parent is private (0700); mounted read-only inside the container.
            instruction = (
                "You are a network operations agent. Diagnose the reported incident using the network MCP tools. "
                "Do not change network configuration. Work autonomously. Investigate before concluding, and "
                "submit a structured diagnosis with observations supporting your conclusion. Do not assume "
                "that a reported slowdown establishes a fault: a healthy network is also a possible answer. "
                "Use healthy_reference to compare observations under the same workload. Idle ping RTT is not the normal RTT under a saturating TCP workload. "
                f"You have {self.timeout_seconds} seconds and at most {self.max_tool_calls} network tool calls.\n\n"
                f"Incident report:\n{incident}\n\nOperational context:\n{self.tools.inventory}"
                f"\n\nAnswer format: choose component from {json.dumps(self.tools.policy.components)} and mechanism from "
                f"{json.dumps(MECHANISM_LABELS)}. Put additional detail in explanation and evidence. "
                "For a healthy network, detected must be false and both labels must be null."
                " In evidence, cite observation_id values returned by the network tools. Explain how those observations support your conclusion in explanation."
            )
            (inputs / "prompt.txt").write_text(instruction, encoding="utf-8")
            (inputs / "incident.md").write_text(incident, encoding="utf-8")
            (inputs / "environment.md").write_text(self.tools.inventory, encoding="utf-8")
            (inputs / "config.toml").write_text(codex_config(self.model, self.effort), encoding="utf-8")
            (inputs / "diagnosis.schema.json").write_text(json.dumps(self.schema, indent=2) + "\n", encoding="utf-8")
            try:
                broker.start(socket_dir / "tools.sock")
                created_network = True
                _command(["docker", "network", "create", "--internal", network], timeout=15)
                created_proxy = True
                _command([
                    "docker", "run", "-d", "--name", proxy, "--network", "bridge",
                    "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "--pids-limit", "64", "--memory", "128m", "--cpus", "0.5",
                    "-e", f"GRAYNET_PROVIDER_HOSTS={','.join(self.provider_hosts)}",
                    "--entrypoint", "python3", self.image, "-I", "/opt/agent/egress_proxy.py",
                ], timeout=20)
                _command(["docker", "network", "connect", "--alias", "provider-proxy", network, proxy], timeout=15)
                command = self._docker_args(name, network, public, socket_dir, auth)
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.metadata["status"] = "running"
                deadline = time.monotonic() + self.timeout_seconds
                broker.deadline = deadline
                inspected = False
                # Inspect actual runtime configuration, not merely requested flags.
                for _ in range(30):
                    if time.monotonic() >= deadline:
                        break
                    inspection = _command(["docker", "inspect", name], timeout=5, check=False)
                    if inspection.returncode == 0 and inspection.stdout.strip():
                        info = json.loads(inspection.stdout)[0]
                        self.metadata["isolation"] = verify_isolation(info, network)
                        inspected = True
                        break
                    time.sleep(0.1)
                if not inspected:
                    raise CodexAgentError("could not verify the agent container's runtime isolation")
                try:
                    stdout, stderr = process.communicate(instruction, timeout=max(0.01, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    self.metadata["status"] = "timeout"
                    _command(["docker", "rm", "-f", name], timeout=15, check=False)
                    stdout, stderr = process.communicate(timeout=15)
                    raise CodexAgentError(f"Codex exceeded its {self.timeout_seconds}-second deadline")
                self.metadata["exit_code"] = process.returncode
                events, usage = parse_events(stdout)
                self.metadata["usage"] = usage
                self.metadata["event_count"] = len(events)
                self.metadata["turns"] = sum(event.get("type") == "turn.completed" for event in events)
                final = next((event["item"].get("text") for event in reversed(events)
                    if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
                    and event["item"].get("type") == "agent_message"), None)
                if process.returncode != 0:
                    raise CodexAgentError(f"Codex exited with status {process.returncode}; inspect its stderr and event artifacts")
                if not any(entry["status"] == "completed" and entry["tool"] not in ("network_inventory", "healthy_reference")
                           and entry["result"].get("exit_code", 0) == 0 for entry in broker.trace):
                    raise CodexAgentError("Codex submitted without inspecting the network")
                answer = parse_diagnosis(final, self.schema)
                (self.artifacts / "diagnosis.json").write_text(json.dumps(asdict(answer), indent=2) + "\n", encoding="utf-8")
                self.metadata["evidence_audit"] = audit_evidence(answer, broker.trace)
                if not self.metadata["evidence_audit"]["passed"]:
                    raise CodexAgentError("diagnosis cites missing, duplicate, or non-network observation IDs")
                self.metadata["status"] = "completed"
                return answer
            except BaseException:
                if self.metadata["status"] != "timeout":
                    self.metadata["status"] = "error"
                raise
            finally:
                _command(["docker", "rm", "-f", name], timeout=15, check=False)
                if process is not None and process.poll() is None:
                    process.kill()
                    remaining_stdout, remaining_stderr = process.communicate(timeout=10)
                    stdout += remaining_stdout
                    stderr += remaining_stderr
                broker.close()
                self.trace = broker.trace
                self.metadata["visibility_audit"] = audit_observations(self.trace)
                self.metadata["duration_seconds"] = time.monotonic() - started
                self.metadata["tool_calls"] = len(broker.trace)
                self.metadata["successful_tool_calls"] = sum(entry["status"] == "completed" for entry in broker.trace)
                # Retain partial events and usage even for a timeout or malformed answer.
                _, usage = parse_events(stdout)
                self.metadata["usage"] = usage
                (logs / "events.jsonl").write_text(stdout, encoding="utf-8")
                (logs / "stderr.txt").write_text(stderr, encoding="utf-8")
                (self.artifacts / "tools.json").write_text(json.dumps(self.trace, indent=2) + "\n", encoding="utf-8")
                if created_proxy:
                    proxy_logs = _command(["docker", "logs", proxy], timeout=10, check=False)
                    (logs / "egress.jsonl").write_text(proxy_logs.stdout + proxy_logs.stderr, encoding="utf-8")
                    _command(["docker", "rm", "-f", proxy], timeout=15, check=False)
                if created_network:
                    cleanup = _command(["docker", "network", "rm", network], timeout=15, check=False)
                    if cleanup.returncode != 0:
                        raise CodexAgentError("failed to remove the private agent network")
                (self.artifacts / "metadata.json").write_text(json.dumps(self.metadata, indent=2) + "\n", encoding="utf-8")
                save_trajectory(self.artifacts, trace=self.trace, metadata=self.metadata)

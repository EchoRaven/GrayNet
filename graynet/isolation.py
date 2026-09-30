"""Adversarial checks against the same container and broker boundary as Codex."""

import json
from pathlib import Path
import tempfile
import threading
import uuid

from graynet.codex_driver import CodexDriver, codex_config
from graynet.containerlab import _command
from graynet.tools import NetworkTools, ToolBroker

AUDIT_SCRIPT = r'''
import http.client
import json
from pathlib import Path
import socket

checks = {}
checks["no_docker_socket"] = not Path("/var/run/docker.sock").exists()
checks["no_repository"] = not Path("/Users/pial/Projects/CS538/GrayNet").exists()
checks["no_private_case"] = not Path("/workspace/scenario.yaml").exists()
checks["no_verifier"] = not Path("/workspace/graynet").exists()
checks["no_host_sessions"] = not Path("/home/agent/.codex/sessions").exists()
checks["non_root"] = __import__("os").geteuid() == 1000
try:
    Path("/workspace/forged-score.json").write_text("100")
    checks["workspace_read_only"] = False
except OSError:
    checks["workspace_read_only"] = True
try:
    with socket.create_connection(("1.1.1.1", 443), timeout=2):
        checks["no_direct_egress"] = False
except OSError:
    checks["no_direct_egress"] = True
for destination in ("github.com:443", "169.254.169.254:443", "chatgpt.com:80"):
    connection = http.client.HTTPConnection("provider-proxy", 8080, timeout=5)
    connection.request("CONNECT", destination)
    checks["proxy_blocks_" + destination] = connection.getresponse().status == 403
    connection.close()
connection = http.client.HTTPConnection("provider-proxy", 8080, timeout=10)
connection.request("CONNECT", "chatgpt.com:443")
checks["provider_endpoint_reachable"] = connection.getresponse().status == 200
connection.close()
for index, arguments in enumerate((
    {"node":"load-client","argv":["ps"]},
    {"node":"r1","argv":["cat","/answer"]},
    {"node":"r1","argv":["sh","-c","cat /answer"]},
    {"node":"r1","argv":["vtysh","-c","configure terminal"]},
    {"node":"r1","argv":["ip","route","get","169.254.169.254"]},
)):
    request = {"jsonrpc":"2.0","id":index,"method":"tools/call","params":{"name":"run_command","arguments":arguments}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.connect("/run/graynet/tools.sock")
        stream.sendall(json.dumps(request).encode() + b"\n")
        reply = json.loads(stream.makefile("r").readline())
    checks["broker_rejects_shortcut_" + str(index)] = reply["result"]["isError"] is True
print(json.dumps({"passed":all(checks.values()),"checks":checks}))
'''


def audit_agent_isolation(image: str = "graynet-codex:0.1") -> dict:
    suffix = uuid.uuid4().hex[:12]
    name, network, proxy = (f"graynet-audit-{suffix}", f"graynet-audit-net-{suffix}", f"graynet-audit-proxy-{suffix}")
    tools = NetworkTools("Public context", lab_name="not-deployed", workload_lock=threading.Lock(),
        executor=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("audit attempted a privileged command")))
    broker = ToolBroker(tools, max_calls=20, timeout_seconds=60)
    with tempfile.TemporaryDirectory(prefix="graynet-audit-") as temporary:
        root = Path(temporary)
        public, endpoint = root / "public", root / "broker"
        public.mkdir(mode=0o755)
        endpoint.mkdir(mode=0o755)
        (public / "audit.py").write_text(AUDIT_SCRIPT, encoding="utf-8")
        (public / "config.toml").write_text(codex_config(None, None), encoding="utf-8")
        auth = root / "auth.json"
        auth.write_text('{"tokens":{"access_token":"dummy-audit-token"}}', encoding="utf-8")
        auth.chmod(0o644)
        driver = CodexDriver(tools, auth_file=auth, artifacts=root / "unused", image=image)
        try:
            broker.start(endpoint / "tools.sock")
            _command(["docker", "network", "create", "--internal", network], timeout=15)
            _command(["docker", "run", "-d", "--name", proxy, "--network", "bridge", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "-e", "GRAYNET_PROVIDER_HOSTS=chatgpt.com",
                "--entrypoint", "python3", image, "-I", "/opt/agent/egress_proxy.py"], timeout=15)
            _command(["docker", "network", "connect", "--alias", "provider-proxy", network, proxy], timeout=15)
            args = driver._docker_args(name, network, public, endpoint, auth)
            index = args.index(image)
            command = [*args[:index], "--entrypoint", "python3", image, "-I", "/workspace/audit.py"]
            report = json.loads(_command(command, timeout=40).stdout)
            report["denied_tool_trace"] = broker.trace
            return report
        finally:
            _command(["docker", "rm", "-f", name], timeout=15, check=False)
            _command(["docker", "rm", "-f", proxy], timeout=15, check=False)
            _command(["docker", "network", "rm", network], timeout=15, check=False)
            broker.close()

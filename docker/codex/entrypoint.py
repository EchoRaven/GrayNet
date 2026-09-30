"""Initialize only this disposable container's Codex home, then execute Codex."""

import os
import json
from pathlib import Path
import shutil
import sys
import subprocess

home = Path(os.environ["CODEX_HOME"])
home.mkdir(parents=True, exist_ok=True)
shutil.copyfile("/run/codex-auth.json", home / "auth.json")
(home / "auth.json").chmod(0o600)
shutil.copyfile("/workspace/config.toml", home / "config.toml")
if sys.argv[1:] == ["--list-models"]:
    process = subprocess.Popen(["codex", "app-server", "-c", "mcp_servers.network.enabled=false"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    def request(identifier, method, params):
        process.stdin.write(json.dumps({"id": identifier, "method": method, "params": params}) + "\n")
        process.stdin.flush()
        for line in process.stdout:
            reply = json.loads(line)
            if reply.get("id") == identifier:
                if "error" in reply:
                    raise RuntimeError("Codex model discovery failed")
                return reply["result"]
        raise RuntimeError("Codex stopped during model discovery")
    try:
        request(1, "initialize", {"clientInfo": {"name": "graynet", "version": "0.1.0"}})
        process.stdin.write('{"method":"initialized","params":{}}\n')
        process.stdin.flush()
        result = request(2, "model/list", {"limit": 100, "includeHidden": False})
        identifier = 3
        while result.get("nextCursor"):
            page = request(identifier, "model/list", {"limit": 100, "includeHidden": False, "cursor": result["nextCursor"]})
            result["data"].extend(page["data"])
            result["nextCursor"] = page.get("nextCursor")
            identifier += 1
        print(json.dumps(result), flush=True)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
    sys.exit(0)
os.execvp("codex", ["codex", *sys.argv[1:]])

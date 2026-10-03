import json
from pathlib import Path
import socket
import subprocess
import threading
import time
import tempfile

import pytest

from graynet.tools import NetworkTools, ToolBroker, validate_command


@pytest.mark.parametrize("node,argv", [
    ("r1", ["vtysh", "-c", "show bgp ipv4 unicast summary json"]),
    ("r2", ["vtysh", "-c", "show interface json"]),
    ("r1", ["tc", "-s", "qdisc", "show", "dev", "eth4"]),
    ("r2", ["tc", "-s", "qdisc", "show", "dev", "eth1"]),
    ("user-client", ["ip", "-j", "-s", "link", "show", "dev", "eth1"]),
    ("r1", ["ip", "-j", "-s", "link", "show"]),
    ("r2", ["ip", "route", "get", "10.1.0.2"]),
    ("user-client", ["ping", "-c", "3", "-W", "1", "10.2.0.2"]),
    ("user-server", ["ss", "-tin"]),
])
def test_generic_read_only_commands(node, argv):
    validate_command(node, argv)


@pytest.mark.parametrize("node,argv", [
    ("load-client", ["ps"]), ("r1", ["cat", "/etc/frr/frr.conf"]),
    ("r1", ["sh", "-c", "ip route show"]), ("r1", ["ip", "route", "flush", "table", "main"]),
    ("r1", ["vtysh", "-c", "show ip route json; configure terminal"]),
    ("r1", ["vtysh", "-c", "show running-config"]),
    ("r1", ["tc", "-s", "qdisc", "show", "dev", "eth0"]),
    ("r2", ["ip", "route", "get", "169.254.169.254"]),
    ("r1", ["ip", "route", "get", "10.2.0.2", ";", "cat", "/answer"]),
    ("user-client", ["iperf3", "-c", "10.2.0.2", "-t", "999"]),
    ("user-client", ["ping", "-c", "99999", "-W", "1", "10.2.0.2"]),
    ("r1", ["ip", "-j", "-s", "link", "show", "dev", "eth3;cat /answer"]),
])
def test_rejects_shortcuts_mutations_and_unbounded_probes(node, argv):
    with pytest.raises(ValueError):
        validate_command(node, argv)


def make_tools():
    def execute(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, '{"end":{"sum_received":{"bits_per_second":40000000}}}', "")
    return NetworkTools("Public service context", lab_name="test", workload_lock=threading.Lock(), executor=execute)


def call_message(name="network_inventory", arguments=None):
    return {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}


def test_mcp_protocol_budget_and_errors():
    broker = ToolBroker(make_tools(), max_calls=2, timeout_seconds=10)
    init = broker.dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert broker.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert not broker.dispatch(call_message())["result"]["isError"]
    assert not broker.dispatch(call_message("throughput_probe"))["result"]["isError"]
    assert broker.dispatch(call_message())["result"]["isError"]
    assert len(broker.trace) == 3
    assert broker.trace[1]["result"]["throughput_mbps"] == 40


def test_denied_calls_are_traced_and_do_not_execute():
    tools = make_tools()
    tools.executor = lambda *args, **kwargs: pytest.fail("denied call reached Docker")
    broker = ToolBroker(tools, max_calls=5, timeout_seconds=10)
    result = broker.dispatch(call_message("run_command", {"node": "load-client", "argv": ["ps"]}))
    assert result["result"]["isError"]
    assert broker.trace[0]["status"] == "error"
    broker.deadline = time.monotonic() - 1
    assert broker.dispatch(call_message())["result"]["isError"]
    assert "time budget" in broker.trace[1]["error"]


@pytest.mark.parametrize("node", ["r1", "load-client", "../../answer"])
def test_resource_probe_is_not_a_private_file_or_controller_endpoint(node):
    tools = make_tools()
    tools.executor = lambda *args, **kwargs: pytest.fail("denied resource call reached Docker")
    with pytest.raises(ValueError):
        tools.call("resource_probe", {"node": node})


def test_cpu_probe_reports_usage_without_processes_or_injector_names(monkeypatch):
    from graynet.tools import cpu_statistics
    values = iter(["usage_usec 100\nnr_throttled 0\nthrottled_usec 0\n",
                   "usage_usec 50100\nnr_throttled 5\nthrottled_usec 20000\n", "10000 100000\n"])
    monkeypatch.setattr("graynet.tools.time.sleep", lambda seconds: None)
    times = iter([10.0, 10.5])
    monkeypatch.setattr("graynet.tools.time.monotonic", lambda: next(times))
    monkeypatch.setattr("graynet.tools._read_cgroup", lambda pid, name: next(values))
    output = cpu_statistics(lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "1234", ""), "owned-endpoint")
    assert output["allocation_utilization"] == 1
    assert output["cpu_usage_cores"] == 0.1 and output["throttled_periods"] == 5
    assert "sha256sum" not in json.dumps(output) and "/sys/" not in json.dumps(output)


def test_every_successful_network_observation_has_a_traceable_id():
    broker = ToolBroker(make_tools(), max_calls=2, timeout_seconds=10)
    response = broker.dispatch(call_message("throughput_probe"))
    output = json.loads(response["result"]["content"][0]["text"])
    assert output["observation_id"] == broker.trace[0]["observation_id"] == "obs-0001"


def test_broker_over_real_unix_socket():
    broker = ToolBroker(make_tools(), max_calls=5, timeout_seconds=10)
    # macOS AF_UNIX paths are limited to 104 bytes; pytest's default is longer.
    with tempfile.TemporaryDirectory(prefix="graynet-test-", dir="/tmp") as directory:
        path = Path(directory) / "tools.sock"
        broker.start(path)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.connect(str(path))
                connection.sendall(json.dumps(call_message()).encode() + b"\n")
                reply = json.loads(connection.makefile("r").readline())
            assert reply["id"] == 3
            assert "Public service context" in reply["result"]["content"][0]["text"]
        finally:
            broker.close()

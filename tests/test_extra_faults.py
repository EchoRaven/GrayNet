import json
from dataclasses import replace
from pathlib import Path

import pytest

from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.extra_faults import BgpDetour, LinkDown, LinkFlap, MtuMismatch, TcpBuffer
from graynet.environments.faults import CompositeFault
from graynet.runtime.commands import CommandError
from graynet.scenarios.definitions import load_case

ROOT = Path(__file__).parent.parent
SINGLE = load_case(ROOT / "cases" / "mesh_jitter")
BASE = {"node": "r15", "interface": "eth4", "duration_seconds": 240}


def _backend(fault: dict) -> ContainerlabBackend:
    return ContainerlabBackend(replace(SINGLE, fault=fault))


@pytest.mark.parametrize(
    ("spec", "options"),
    [
        (
            {"kind": "link_loss_burst", "enter_percent": 1, "leave_percent": 20},
            ["loss", "gemodel", "1%", "20%"],
        ),
        (
            {"kind": "link_shallow_buffer", "delay_ms": 5, "limit_packets": 6},
            ["delay", "5ms", "limit", "6"],
        ),
    ],
)
def test_new_netem_impairments_build_bounded_options(spec, options) -> None:
    fault = _backend({**BASE, **spec, "seed": 5}).fault
    assert fault.netem_options() == [*options, "seed", "5"]
    assert fault.qdisc == "netem"


def test_policer_uses_a_token_bucket_and_rejects_bad_rates() -> None:
    fault = _backend({**BASE, "kind": "link_policer", "rate_mbps": 20, "burst_kbytes": 16}).fault
    assert fault.qdisc == "tbf"
    with pytest.raises(ValueError, match="burst_kbytes"):
        _backend({**BASE, "kind": "link_policer", "rate_mbps": 20})


@pytest.mark.parametrize(
    ("spec", "cls"),
    [
        ({"kind": "link_mtu_mismatch", "mtu": 1400}, MtuMismatch),
        ({"kind": "link_down"}, LinkDown),
        ({"kind": "bgp_detour", "prepend": 5}, BgpDetour),
        ({"kind": "link_flap", "down_seconds": 12, "up_seconds": 8}, LinkFlap),
    ],
)
def test_interface_faults_build_their_controller(spec, cls) -> None:
    fault = _backend({**BASE, **spec}).fault
    assert isinstance(fault, cls)
    assert fault.changes_routing == (cls in (LinkDown, BgpDetour, LinkFlap))


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"kind": "link_mtu_mismatch", "mtu": 1500}, "mtu"),
        ({"kind": "link_mtu_mismatch", "mtu": 1400, "interface": "eth9"}, "managed data-plane"),
        ({"kind": "link_down", "extra": 1}, "unexpected injector fields"),
        ({"kind": "bgp_detour", "prepend": 0}, "prepend"),
        ({"kind": "link_flap", "down_seconds": 1, "up_seconds": 8}, "down_seconds"),
    ],
)
def test_interface_faults_reject_bad_specs(spec, message) -> None:
    with pytest.raises(ValueError, match=message):
        _backend({**BASE, **spec})


def test_tcp_buffer_targets_only_service_endpoints() -> None:
    spec = {
        "kind": "tcp_buffer",
        "direction": "receive",
        "max_bytes": 24576,
        "duration_seconds": 240,
    }
    fault = _backend({**spec, "node": "user-server"}).fault
    assert isinstance(fault, TcpBuffer)
    assert fault.key == "net.ipv4.tcp_rmem"
    with pytest.raises(ValueError, match="client or server"):
        _backend({**spec, "node": "r15"})
    with pytest.raises(ValueError, match="direction"):
        _backend({**spec, "node": "user-client", "direction": "sideways"})


def test_tcp_buffer_applies_and_restores_the_sysctl(monkeypatch) -> None:
    backend = _backend(
        {
            "kind": "tcp_buffer",
            "node": "user-client",
            "direction": "send",
            "max_bytes": 24576,
            "duration_seconds": 240,
        }
    )
    state = {"value": "4096 16384 4194304"}
    calls = []

    def docker(node, *args, **kwargs):
        calls.append((node, args))
        if args[:2] == ("sysctl", "-n"):
            return state["value"]
        if args[:2] == ("sysctl", "-w"):
            state["value"] = args[2].split("=", 1)[1]
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(backend, "_docker", docker)
    monkeypatch.setattr("graynet.environments.extra_faults.time.sleep", lambda _: None)
    backend.fault.start()
    assert state["value"] == "4096 16384 24576"
    backend.fault.stop()
    assert state["value"] == "4096 16384 4194304"
    assert all(node == "user-client" for node, _ in calls)


def test_checks_tolerate_route_changes_only_while_a_routing_fault_is_active(monkeypatch) -> None:
    backend = _backend({**BASE, "kind": "link_down"})

    def broken_bgp(node):
        raise CommandError("session down")

    monkeypatch.setattr(backend, "_bgp_summary", broken_bgp)
    monkeypatch.setattr(backend, "_route", lambda *a: (_ for _ in ()).throw(CommandError("moved")))
    monkeypatch.setattr(backend, "_ping", lambda *a: {"ping": "", "rtt_avg_ms": 10.0})
    with pytest.raises(CommandError):
        backend._checks()
    backend.fault.active = True
    checks = backend._checks()
    assert all("changed" in value for value in checks["bgp"].values())
    assert all("changed" in value for value in checks["routes"].values())


def test_composite_accepts_new_primitives_and_reports_routing_changes() -> None:
    fault = _backend(
        {
            "kind": "composite",
            "duration_seconds": 300,
            "faults": [
                {"kind": "link_mtu_mismatch", "node": "r15", "interface": "eth4", "mtu": 1400},
                {
                    "kind": "tcp_buffer",
                    "node": "user-server",
                    "direction": "receive",
                    "max_bytes": 24576,
                },
            ],
        }
    ).fault
    assert isinstance(fault, CompositeFault)
    assert not fault.changes_routing
    with pytest.raises(ValueError, match="share an impaired interface"):
        _backend(
            {
                "kind": "composite",
                "duration_seconds": 300,
                "faults": [
                    {"kind": "link_mtu_mismatch", "node": "r15", "interface": "eth4", "mtu": 1400},
                    {"kind": "link_down", "node": "r15", "interface": "eth4"},
                ],
            }
        )


def test_bench_check_list_is_well_formed() -> None:
    bench = ROOT / "bench" / "single"
    if not (bench / "answer_key.json").exists():
        pytest.skip("bench check list not generated")
    key = json.loads((bench / "answer_key.json").read_text(encoding="utf-8"))
    assert key["questions_total"] == len(key["questions"])
    for question in key["questions"]:
        case = load_case(bench.parent / question["case"])
        assert case.case_id == question["id"]
        ContainerlabBackend(case)  # Every fault spec and answer contract builds and audits.


def _write_case(tmp_path: Path, fault: dict, truth: dict) -> Path:
    import yaml

    raw = yaml.safe_load((ROOT / "cases" / "mesh_jitter" / "scenario.yaml").read_text())
    import os

    case = tmp_path / "case"
    case.mkdir(parents=True)
    target = ROOT / "environments" / raw["network"] / "topology.clab.yml"
    raw["topology"] = os.path.relpath(target, case)
    raw.update(fault=fault, ground_truth=truth)
    if not truth["anomaly"]:
        raw["validation"] = {
            key: value for key, value in raw["validation"].items() if key != "direction"
        } | {"effect": "stable"}
    (case / "scenario.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return case


def test_healthy_control_may_run_only_decoys(tmp_path) -> None:
    from graynet.scenarios.definitions import CaseFormatError

    decoy = {"kind": "link_loss", "node": "r15", "interface": "eth4", "loss_percent": 2}
    healthy = {"anomaly": False, "diagnosis": "No fault affects the service."}
    composite = {"kind": "composite", "duration_seconds": 300, "faults": [{**decoy, "decoy": True}]}
    with pytest.raises(CaseFormatError, match="healthy control"):
        load_case(_write_case(tmp_path, {**decoy, "duration_seconds": 300}, healthy))
    case = load_case(_write_case(tmp_path / "ok", composite, healthy))
    assert case.ground_truth.anomaly is False


def test_graynetbench_is_well_formed() -> None:
    bench = ROOT / "bench" / "graynetbench"
    if not (bench / "answer_key.json").exists():
        pytest.skip("GraynetBench not generated")
    key = json.loads((bench / "answer_key.json").read_text(encoding="utf-8"))
    assert key["questions_total"] == len(key["questions"]) == 200
    for question in key["questions"]:
        ContainerlabBackend(load_case(bench.parent / question["case"]))

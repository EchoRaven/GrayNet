from dataclasses import replace
from pathlib import Path

from graynet.case import load_case
from graynet.integrity import audit_case, audit_evidence, audit_observations, environment_fingerprint
from graynet.network import load_network
from graynet.scoring import Diagnosis

ROOT = Path(__file__).parents[1]
CASE = load_case(ROOT / "cases/link_loss")
NETWORK = load_network(CASE)


def test_static_case_audit_rejects_answer_leaks_and_impossible_labels():
    assert audit_case(CASE, NETWORK)["passed"]
    for public in [CASE.prompt + CASE.case_id, CASE.prompt + CASE.title, CASE.prompt + " ground_truth:"]:
        assert not audit_case(replace(CASE, prompt=public), NETWORK)["passed"]
    truth = replace(CASE.ground_truth, component="not-managed", component_aliases=())
    assert not audit_case(replace(CASE, ground_truth=truth), NETWORK)["passed"]


def test_matched_cases_share_fingerprint_but_operational_changes_do_not():
    healthy = load_case(ROOT / "cases/healthy_control")
    assert environment_fingerprint(CASE, NETWORK) == environment_fingerprint(healthy, load_network(healthy))
    changed = replace(CASE, workload={**CASE.workload, "duration_seconds": 8})
    assert environment_fingerprint(changed, NETWORK) != environment_fingerprint(CASE, NETWORK)


def test_evidence_ids_must_reference_real_network_observations():
    trace = [{"observation_id": "obs-0001", "tool": "throughput_probe", "status": "completed"},
             {"observation_id": "obs-0002", "tool": "network_inventory", "status": "completed"},
             {"observation_id": "obs-0003", "tool": "run_command", "status": "error"},
             {"observation_id": "obs-0004", "tool": "run_command", "status": "completed", "result": {"exit_code": 1}}]
    answer = Diagnosis(True, "r2:eth3", "packet_loss", "Loss is observed.", ("obs-0001",))
    assert audit_evidence(answer, trace)["passed"]
    for refs in [(), ("obs-0002",), ("obs-0003",), ("obs-0004",), ("obs-9999",), ("throughput was low",), ("obs-0001", "obs-0001")]:
        assert not audit_evidence(replace(answer, evidence=refs), trace)["passed"]


def test_visibility_audit_scans_returned_observations_not_command_names():
    trace = [{"observation_id": "obs-0001", "tool": "run_command", "status": "completed",
              "arguments": {"argv": ["tc", "-s", "qdisc", "show", "dev", "eth3"]},
              "result": {"stdout": '{"queues":[{"dropped":2}]}'}}]
    assert audit_observations(trace)["passed"]
    trace.append({"observation_id": "obs-0002", "tool": "run_command", "status": "completed",
                  "result": {"stdout": '[{"ifname":"eth3","qdisc":"netem"}]'}})
    report = audit_observations(trace)
    assert not report["passed"]
    assert report["findings"] == [{"observation_id": "obs-0002", "marker": "emulator_queue"}]

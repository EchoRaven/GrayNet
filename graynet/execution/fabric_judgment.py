"""Score completed fabric runs with the semantic checklist."""

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path

import yaml

from graynet.agents.fabric_codex import parse_fabric_answer
from graynet.artifacts.records import path_component, validate_result_record, write_json
from graynet.environments.fabric import expected_fabric_scope
from graynet.environments.fabric_control import CONTROL_PROFILE
from graynet.environments.fabric_dns import DNS_WORKLOAD, HIJACK, LEAK, OVERLAP
from graynet.environments.fabric_dns_cache import FAULTS as DNS_CACHE_FAULTS
from graynet.environments.fabric_dns_cache import WORKLOAD as DNS_CACHE_WORKLOAD
from graynet.environments.fabric_dnssec_cache import FAULTS as DNSSEC_CACHE_FAULTS
from graynet.environments.fabric_dnssec_cache import WORKLOAD as DNSSEC_CACHE_WORKLOAD
from graynet.environments.fabric_edge import EDGE_KINDS
from graynet.environments.fabric_health import PROFILE as HEALTH_PROFILE
from graynet.environments.fabric_health_queue import PROFILE as HEALTH_QUEUE_PROFILE
from graynet.environments.fabric_http_body import WORKLOAD as HTTP_BODY_WORKLOAD
from graynet.environments.fabric_multisite import (
    APPLICATION_FAULT,
    COMBINED_FAULT,
    NETWORK_FAULT,
    PLACEMENTS,
)
from graynet.environments.fabric_multisite import NETWORK as MULTISITE_NETWORK
from graynet.environments.fabric_operations import FAULTS as OPERATIONS_FAULTS
from graynet.environments.fabric_pool import POOL_PROFILE
from graynet.environments.fabric_programming import FAULTS as PROGRAMMING_FAULTS
from graynet.environments.fabric_programming import PROFILE as PROGRAMMING_PROFILE
from graynet.environments.fabric_replication import STALE_READ_CASES
from graynet.environments.fabric_replication import WORKLOAD as REPLICA_WORKLOAD
from graynet.environments.fabric_tcp_close import WORKLOAD as TCP_CLOSE_WORKLOAD
from graynet.environments.fabric_tcp_nat import WORKLOAD as TCP_NAT_WORKLOAD
from graynet.evaluation.fabric_judge import FabricJudgment, fabric_judge_identity, judge_fabric
from graynet.evaluation.judge import EvaluationResult
from graynet.evaluation.models import JudgmentModel
from graynet.scenarios.definitions import FABRIC_WORKLOADS, OPERATIONS_WORKLOAD, CaseDefinition


def fabric_evaluation_identity(model: JudgmentModel, case: CaseDefinition) -> dict:
    """Select the same case rubric for local and remote execution."""
    profile = case.workload.get("profile")
    kind = case.workload["kind"]
    profiles = {
        POOL_PROFILE: "pool",
        CONTROL_PROFILE: "control",
        PROGRAMMING_PROFILE: "programming",
        HEALTH_PROFILE: "health",
        HEALTH_QUEUE_PROFILE: "health_queue",
    }
    workloads = {
        DNS_WORKLOAD: "dns",
        DNS_CACHE_WORKLOAD: "dns_cache",
        DNSSEC_CACHE_WORKLOAD: "dnssec_cache",
        REPLICA_WORKLOAD: "replication",
        TCP_CLOSE_WORKLOAD: "tcp_close",
        TCP_NAT_WORKLOAD: "tcp_nat",
        HTTP_BODY_WORKLOAD: "http_body",
        OPERATIONS_WORKLOAD: "operations",
    }
    options = {name: profile == value for value, name in profiles.items()}
    options.update({name: kind == value for value, name in workloads.items()})
    return fabric_judge_identity(
        model,
        causal=case.fault["kind"] in EDGE_KINDS,
        multisite=case.network == MULTISITE_NETWORK and not any(options.values()),
        **options,
    )


def recorded_reference(run: dict, truth: dict, evidence: dict) -> dict:
    """Read the private scope and service outcome captured with this attempt."""
    impact = evidence["phases"]["incident"]["impact"]["service_violation"]
    if type(impact) is not bool or type(truth.get("anomaly")) is not bool:
        raise ValueError("fabric judgment needs the recorded fault and service states")
    archive = [
        entry
        for name, entry in evidence["source_snapshot"].items()
        if name.endswith("/scenario.yaml")
    ]
    if len(archive) != 1:
        raise ValueError("fabric judgment needs exactly one archived scenario")
    content = archive[0]["content"]
    if hashlib.sha256(content.encode()).hexdigest() != archive[0]["sha256"]:
        raise ValueError("archived fabric scenario hash does not match")
    scenario = yaml.safe_load(content)
    if scenario["id"] != run["case_id"] or scenario["workload"]["kind"] not in FABRIC_WORKLOADS:
        raise ValueError("archived scenario does not match the fabric run")
    kind = scenario["fault"]["kind"]
    if scenario["workload"]["kind"] == OPERATIONS_WORKLOAD:
        gap, body = OPERATIONS_FAULTS[kind]
        causes = (["response"] if body else []) + (
            ["checker"] if gap and scenario["workload"]["checker_workers"] == 2 else []
        )
        return {**truth, "service_violation": impact, "operations_faults": causes}
    if scenario["workload"].get("profile") == HEALTH_QUEUE_PROFILE:
        return {**truth, "service_violation": impact, "health_queue": True}
    if scenario["workload"].get("profile") == HEALTH_PROFILE:
        return {**truth, "service_violation": impact, "health_feedback": True}
    if scenario["workload"]["kind"] == HTTP_BODY_WORKLOAD:
        return {**truth, "service_violation": impact, "http_body": True}
    if scenario["workload"]["kind"] == TCP_NAT_WORKLOAD:
        return {
            **truth,
            "service_violation": impact,
            "tcp_nat_modes": {
                "none": [],
                "untranslated_tcp_reply": ["untranslated"],
                "discarded_tcp_reply": ["discarded"],
                "mixed_tcp_replies": ["untranslated", "discarded"],
            }[kind],
        }
    if scenario["workload"]["kind"] == TCP_CLOSE_WORKLOAD:
        return {**truth, "service_violation": impact, "tcp_close": True}
    if scenario["workload"]["kind"] == DNSSEC_CACHE_WORKLOAD:
        return {
            **truth,
            "service_violation": impact,
            "dnssec_cache_faults": DNSSEC_CACHE_FAULTS[kind],
        }
    if scenario["workload"]["kind"] == DNS_CACHE_WORKLOAD:
        return {
            **truth,
            "service_violation": impact,
            "dns_cache_faults": DNS_CACHE_FAULTS[kind],
        }
    if scenario["workload"].get("profile") == PROGRAMMING_PROFILE:
        return {
            **truth,
            "service_violation": impact,
            "programming_gaps": PROGRAMMING_FAULTS[kind],
        }
    if scenario["workload"]["kind"] == REPLICA_WORKLOAD:
        original, promoted = PLACEMENTS[scenario["workload"]["placement"]]
        return {
            **truth,
            "service_violation": impact,
            "replication": True,
            "former_writer": f"{original}-api",
            "current_writer": f"{promoted if truth['anomaly'] else original}-api",
            "stale_read": kind in STALE_READ_CASES,
        }
    if scenario["workload"].get("profile") == CONTROL_PROFILE:
        return {
            **truth,
            "service_violation": impact,
            "control_plane": True,
            "long_backup": bool(scenario["workload"].get("backup_delay_ms")),
        }
    if scenario["workload"]["kind"] == DNS_WORKLOAD:
        return {
            **truth,
            "service_violation": impact,
            "dns_faults": {
                "none": [],
                LEAK: ["leak"],
                HIJACK: ["hijack"],
                OVERLAP: ["leak", "hijack", "interaction"],
            }[kind],
        }
    if scenario["workload"].get("profile") == POOL_PROFILE:
        workload = scenario["workload"]
        return {
            **truth,
            "service_violation": impact,
            "pool": True,
            "affected_traffic": (workload["client"], workload["server"])
            if truth["anomaly"]
            else None,
        }
    if scenario.get("network") == MULTISITE_NETWORK:
        clients, services = PLACEMENTS[scenario["workload"]["placement"]]
        faults = []
        if kind in (NETWORK_FAULT, COMBINED_FAULT):
            faults.append("network")
        if kind in (APPLICATION_FAULT, COMBINED_FAULT):
            faults.append("application")
        return {
            **truth,
            "service_violation": impact,
            "multisite_faults": faults,
            "network_scope": {"client_site": clients, "service_site": services}
            if "network" in faults
            else None,
            "application_scope": {"replica": f"{services}-api"}
            if "application" in faults
            else None,
        }
    return {
        **truth,
        "affected_traffic": expected_fabric_scope(scenario["fault"]),
        "service_violation": impact,
        **({"causal_chain": True} if kind in EDGE_KINDS else {}),
    }


def judge_fabric_record(
    model: JudgmentModel, directory: Path, record: dict, context: dict, trace: list[dict]
) -> EvaluationResult[FabricJudgment]:
    """Grade a completed diagnosis after independent case admission."""
    run = record["run"]
    if (
        "fabric_evaluation" not in run
        or run["status"] != "valid"
        or run["agent_status"] != "completed"
    ):
        raise ValueError("expected a valid fabric run with a completed diagnosis")
    reference = recorded_reference(run, record["ground_truth"], record["evidence"])
    return judge_fabric(
        model,
        directory,
        reference,
        parse_fabric_answer(run["agent_answer"]),
        trace,
        incident=context["incident"],
        environment=context["environment"],
    )


def rescore_fabric_runs(
    directories: Iterable[Path], output: Path, model: JudgmentModel
) -> list[dict]:
    """Grade saved attempts into a new directory, with their inputs verified."""
    sources = [path.resolve() for path in directories]
    output = output.resolve()
    if any(output.is_relative_to(source) for source in sources):
        raise ValueError("put the judge output outside the original run directories")
    output.mkdir(parents=True, exist_ok=False)
    reports = []
    for index, directory in enumerate(sources, 1):
        manifest = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        if manifest["status"] != "finished":
            raise ValueError(f"fabric run is unfinished: {directory}")
        loaded = {}
        for relative in (
            "result.json",
            "evaluator/evidence.json",
            "agent/input/context.json",
            "agent/tools.json",
        ):
            raw = (directory / relative).read_bytes()
            if hashlib.sha256(raw).hexdigest() != manifest["artifacts"][relative]["sha256"]:
                raise ValueError(f"saved artifact hash does not match: {directory / relative}")
            loaded[relative] = json.loads(raw)
        record = validate_result_record(loaded["result.json"], directory / "result.json")
        record["evidence"] = loaded["evaluator/evidence.json"]
        case_id = record["run"]["case_id"]
        destination = output / f"{index:02d}-{path_component(case_id)}"
        result = judge_fabric_record(
            model,
            destination,
            record,
            loaded["agent/input/context.json"],
            loaded["agent/tools.json"],
        )
        reports.append(
            {
                "case_id": case_id,
                "source_run": str(directory),
                "source_result_sha256": manifest["artifacts"]["result.json"]["sha256"],
                "evaluation": asdict(result),
            }
        )
        write_json(output / "summary.json", reports)
        if "evaluation login is unavailable" in (result.error or ""):
            break
    return reports

"""Predefined visibility and evidence-provenance checks, not an LLM judge."""

import hashlib
import json
import re
from typing import Any

from graynet.case import CaseDefinition
from graynet.network import NetworkSpec
from graynet.scoring import Diagnosis

MECHANISMS = ("congestion", "packet_loss", "delay", "endpoint_overload", "routing", "multiple", "unknown")


def audit_case(case: CaseDefinition, network: NetworkSpec) -> dict[str, Any]:
    public = case.prompt + "\n" + case.environment
    truth = case.ground_truth
    components = {label.casefold() for label in network.policy.components}
    mechanisms = {label.casefold() for label in MECHANISMS}
    checks = {
        "public_input_has_no_case_id": case.case_id.casefold() not in public.casefold(),
        "public_input_has_no_private_title": case.title.casefold() not in public.casefold(),
        "public_input_has_no_private_manifest": not any(token in public for token in ("ground_truth:", "loss_percent:", "rates_mbps:", "scenario.yaml", "answer key:")),
        "controllers_not_managed": not {network.background["client"], network.background["server"]} & set(network.policy.interfaces),
        "reference_component_is_submittable": not truth.anomaly or any(label.casefold() in components for label in (truth.component, *truth.component_aliases)),
        "reference_mechanism_is_submittable": not truth.anomaly or any(label.casefold() in mechanisms for label in (truth.mechanism, *truth.mechanism_aliases)),
        "workload_endpoints_match_policy": case.workload["client"] == network.policy.client and case.workload["server_ip"] == network.policy.server_ip,
    }
    return {"passed": all(checks.values()), "checks": checks,
            "scope": "Static visibility and answer-contract checks; not proof of fidelity or semantic diagnosis quality."}


def environment_fingerprint(case: CaseDefinition, network: NetworkSpec) -> str:
    # Excludes the selected fault and private reference so matched cases share
    # an environment cohort. Any operational/workload/config change separates it.
    value = {"profile": network.path.read_text(), "topology": case.topology.read_text(),
             "configs": {path.name: path.read_text() for path in network.bound_files},
             "workload": case.workload, "prompt": case.prompt, "environment": case.environment}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def audit_evidence(answer: Diagnosis, trace: list[dict[str, Any]]) -> dict[str, Any]:
    observed = {entry.get("observation_id"): entry for entry in trace if entry.get("status") == "completed" and entry.get("tool") != "network_inventory"}
    references = list(answer.evidence)
    invalid = [reference for reference in references if not re.fullmatch(r"obs-[0-9]{4,}", reference) or reference not in observed]
    duplicate = len(set(references)) != len(references)
    return {"passed": bool(references) and not invalid and not duplicate,
            "references": references, "invalid_references": invalid, "duplicate_references": duplicate,
            "observed_tools": [observed[reference]["tool"] for reference in references if reference in observed],
            "scope": "Confirms cited observations exist; does not grade whether the explanation follows from them."}

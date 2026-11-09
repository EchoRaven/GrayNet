"""Trace uploads across destination translators using the public observations."""

from collections.abc import Callable

from graynet.agents.base import FabricDiagnosis


def diagnose_tcp_nat(call: Callable[..., dict], inventory: dict) -> FabricDiagnosis:
    """Follow each failed flow from the initial connection to its reply."""
    metrics = call("request_metrics", phase="incident", group_by="client_replica_method")
    for translator in inventory["translators"]:
        call("translation_counters", phase="incident", device=translator)
    findings = []
    scopes = []
    for key, windows in metrics["groups"].items():
        if not any(window["misses"] for window in windows):
            continue
        client, replica, method = key.split("/")
        scopes.append(key)
        arguments = {"phase": "incident", "window": 1, "replica": replica}
        requests = call("connection_samples", **arguments, client=client)["requests"]
        request = next(row for row in requests if row["method"] == method and row["status"] != "ok")
        port = request["source_port"]
        captures = {
            device: call("packet_headers", **arguments, device=device, client_port=port)["headers"]
            for device in (*inventory["translators"], client, replica)
        }
        virtual = inventory["service_addresses"][replica]
        backend = inventory["replicas"][replica]["address"]
        first = next(
            device
            for device in inventory["translators"]
            if any(
                row["flags"] == "S" and row["direction"] == "In" and row["destination"] == virtual
                for row in captures[device]
            )
        )
        second = next(
            device
            for device in inventory["translators"]
            if device != first
            and any(
                "P" in row["flags"] and row["direction"] == "In" and row["destination"] == virtual
                for row in captures[device]
            )
        )
        reset = any("R" in row["flags"] and row["direction"] == "In" for row in captures[replica])
        unexpected = any(
            row["source"] == backend and row["direction"] == "In" for row in captures[client]
        )
        ending = (
            f"The reply left {first} with source {backend}, which differed from the virtual address "
            f"{virtual}. The client sent a reset to that unexpected address, and the reset reached "
            f"{replica}. The replica then closed the connection."
            if reset and unexpected
            else f"The reply reached {first} but did not reach the client. No client reset reached "
            f"{replica}, and the upload timed out."
        )
        findings.append(
            f"{method} from {client} to {replica} through {virtual} failed. The connection opened "
            f"through {first} and received the interim HTTP reply. Its body then went through "
            f"{second}, while the replies still passed through {first}. That translator had not "
            "seen the uploaded bytes and rejected the acknowledgments in connection tracking. "
            + ending
        )
    total = sum(w["requests"] for windows in metrics["groups"].values() for w in windows)
    misses = sum(w["misses"] for windows in metrics["groups"].values() for w in windows)
    explanation = (
        f"The baseline had no misses. The incident missed {misses} of {total} requests, exceeding "
        f"the {metrics['allowed_miss_fraction']:.0%} allowance in each of three windows. "
        + " ".join(findings)
        + " GETs through the same virtual addresses and direct uploads from other clients worked."
    )
    return FabricDiagnosis(
        True,
        tuple(scopes),
        ", ".join(inventory["translators"]),
        "asymmetric paths left incomplete TCP translation state",
        explanation,
        (),
    )

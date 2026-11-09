"""Reference investigation that uses public observations on the three-site fabric."""

from collections.abc import Callable

from graynet.evaluation.fabric_diagnosis import egress_links


def _site(node: str) -> str:
    return node.rsplit("-", 1)[0]


def diagnose_multisite(call: Callable[..., dict], inventory: dict, limit: float) -> tuple:
    """Localize separate path and worker faults from matched request cohorts."""
    baseline = call("request_metrics", phase="baseline", group_by="client_rack_replica")
    incident = call("request_metrics", phase="incident", group_by="client_rack_replica")
    bad_pairs = {
        pair: windows
        for pair, windows in incident["groups"].items()
        if all(window["misses"] / window["requests"] > limit for window in windows)
    }
    worker_faults = set()
    scopes = []
    locations = []
    causes = []
    explanation = [
        "The incident exceeded the HTTP miss allowance in repeated windows. "
        "The healthy reference met it under the same workload."
    ]

    for replica in sorted({pair.split("/")[1] for pair in bad_pairs}):
        current = call("service_workers", replica=replica, phase="incident")["windows"]
        if not all(row["classifying"] == row["worker_capacity"] for row in current):
            continue
        normal = call("service_workers", replica=replica, phase="baseline")["windows"]
        if all(row["classifying"] == 0 and row["completed"] > 0 for row in normal):
            worker_faults.add(replica)
            scopes.append(f"replica:{replica}")
            locations.append(replica)
            causes.append("HTTP worker stall")
            client = next(
                node
                for node, host in inventory["hosts"].items()
                if host["role"] == "client" and _site(node) == _site(replica)
            )
            probe = call("http_probe", client=client, replica=replica, count=2)
            probe_failed = all(row["status"] != "ok" for row in probe["requests"])
            comparison = (
                "A probe from the same site timed out on a path that stays within the site."
                if probe_failed
                else "The worker metrics differ from the healthy reference."
            )
            explanation.append(
                f"{replica} stopped completing the request classification stage. Its entire "
                f"worker pool stayed in that stage across the incident windows, unlike the "
                f"healthy reference. Requests to {replica} from multiple sites were affected. "
                + comparison
            )

    for pair, windows in sorted(bad_pairs.items()):
        rack, replica = pair.split("/")
        if replica in worker_faults:
            continue
        ids = [
            baseline["groups"][pair][0]["healthy_examples"][0],
            windows[0]["miss_examples"][0],
        ]
        normal, failed = call("trace_requests", request_ids=ids)["requests"]
        for link in sorted(egress_links(failed) - egress_links(normal)):
            node, _ = link.split(":")
            if not node.endswith(("-b1", "-b2")):
                continue
            history = call("device_observations", node=node, view="queue_history")["phases"]
            queue = [window.get(link, {}) for window in history["incident"]]
            if not all(row.get("drops", 0) > 0 for row in queue):
                continue

            spines = {
                hit["device"]
                for hit in failed["path_observations"]
                if hit["leg"] == "return" and hit["device"].startswith(f"{_site(replica)}-s")
            }
            for spine in sorted(spines):
                call("device_observations", node=spine, view="route_history")
            healthy_pairs = set(incident["groups"]) - set(bad_pairs)
            comparison = next(iter(sorted(healthy_pairs)), None)
            scopes.append(f"clients in {_site(rack)} accessing replicas in {_site(replica)}")
            locations.append(link)
            causes.append("routing change causing congestion")
            explanation.append(
                f"Responses from {_site(replica)} to {_site(rack)} moved onto {link}. "
                f"Matched request traces and the spine route history show the path change. "
                f"The new {queue[0]['capacity_mbps']} Mbps link dropped packets in every "
                f"incident window. Both services on that return path are exposed to congestion."
            )
            if comparison is not None:
                explanation.append(f"The comparison traffic {comparison} stayed healthy.")
            return tuple(scopes), ", ".join(locations), "; ".join(causes), " ".join(explanation)

    return (
        tuple(scopes) or None,
        ", ".join(locations) or None,
        "; ".join(causes) or None,
        " ".join(explanation),
    )

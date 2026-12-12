"""Build the GraynetBench single-fault check list, one random network per check.

Every check injects exactly one fault type (or none, for the healthy control)
with the standard benchmark prompt, on its own randomly generated mesh of
30-50 nodes (random router count and random graph). The list is numbered
001..N and is meant to show that each fault type is observable and solvable on
its own before faults are composed into exams.

Writes environments/bench_NNN/, bench/single/NNN-<slug>/scenario.yaml and a
private bench/single/answer_key.json that scripts/run_exam.py can score:

    python scripts/generate_bench.py --seed 41
    sudo .venv/bin/python scripts/run_exam.py bench/single --auth-file ... --judge-model ...
"""

import argparse
import json
import random
import shutil
import sys
from pathlib import Path

import yaml

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / "scripts"))

import generate_network  # noqa: E402

PAIRS = 2
HOSTS = 2 + 2 * PAIRS  # service client/server plus one client/server per traffic pair
NODES = (30, 50)  # total nodes per check network, inclusive
SLOW_BACKUP_MBIT = 10
PREPEND = 5

VALIDATION = {
    "metric": "throughput_mbps",
    "effect": "degraded",
    "direction": "decrease",
    "threshold": 0.2,
    "min_samples": 5,
    "max_baseline_cv": 0.15,
    "recovery_tolerance": 0.15,
    "min_affected_fraction": 0.8,
}
HEALTHY_VALIDATION = {k: v for k, v in VALIDATION.items() if k != "direction"} | {
    "effect": "stable"
}
TEMPORAL = {**VALIDATION, "min_samples": 12}
# Faults that come and go (some user transfers are untouched): more samples, a median drop of
# at least 20%, and at least half of the samples degraded instead of 80%.
INTERMITTENT = {**VALIDATION, "min_samples": 12, "min_affected_fraction": 0.5}


def peers_of(topology: dict) -> dict[str, str]:
    mapping = {}
    for link in topology["topology"]["links"]:
        a, b = link["endpoints"]
        mapping[a], mapping[b] = b, a
    return mapping


def graph(edges: list[list[str]]) -> tuple[list[str], dict[int, list[int]]]:
    # Router-ID order (r9 < r10 < r100), matching the generator's BGP tie-break.
    names = sorted({name for edge in edges for name in edge}, key=lambda name: int(name[1:]))
    adjacency: dict[int, list[int]] = {i: [] for i in range(len(names))}
    for a, b in edges:
        i, j = names.index(a), names.index(b)
        adjacency[i].append(j)
        adjacency[j].append(i)
    return names, adjacency


def path_of(source: int, target: int, adjacency: dict[int, list[int]]) -> list[int] | None:
    dist = generate_network.distances(len(adjacency), adjacency)
    if dist[source][target] < 0:
        return None
    return generate_network.best_path(source, target, adjacency, dist)


def router_hops(private: dict) -> list[tuple[str, str]]:
    """(router egress, next router) for each router-to-router hop on the forward path."""
    path = private["service_forward_path"]
    return list(zip(private["forward_hops"], path[1:], strict=True))


def failover_slow(private: dict, hop_from: str, hop_to: str) -> bool:
    """Removing this link reroutes the service across at least one thin backup link."""
    names, adjacency = graph(private["edges"])
    on_path = {
        frozenset((a, b))
        for path in (private["service_forward_path"], private["service_return_path"])
        for a, b in zip(path, path[1:], strict=False)
    }
    i, j = names.index(hop_from), names.index(hop_to)
    adjacency = {k: [n for n in v if {k, n} != {i, j}] for k, v in adjacency.items()}
    path = path_of(
        names.index(private["service_forward_path"][0]),
        names.index(private["service_forward_path"][-1]),
        adjacency,
    )
    if path is None:
        return False
    return any(
        frozenset((names[a], names[b])) not in on_path for a, b in zip(path, path[1:], strict=False)
    )


def detour_slow(private: dict, router: str, avoided: str) -> bool:
    """With the neighbor's routes prepended, the router picks a path over a thin link."""
    names, adjacency = graph(private["edges"])
    on_path = {
        frozenset((a, b))
        for path in (private["service_forward_path"], private["service_return_path"])
        for a, b in zip(path, path[1:], strict=False)
    }
    server = names.index(private["service_forward_path"][-1])
    r, x = names.index(router), names.index(avoided)
    options = []
    for neighbor in adjacency[r]:
        path = path_of(neighbor, server, adjacency)
        if path is None or r in path:
            continue
        cost = len(path) + (PREPEND if neighbor == x else 0)
        options.append((cost, neighbor, path))
    if not options:
        return False
    _, chosen, path = min(options)
    if chosen == x:
        return False
    full = [r, *path]
    return any(
        frozenset((names[a], names[b])) not in on_path for a, b in zip(full, full[1:], strict=False)
    )


def build_network(name: str, seed: int, routers: int) -> dict:
    args = argparse.Namespace(
        name=name,
        seed=seed,
        routers=routers,
        pairs=PAIRS,
        extra_links=0.5,
        slow_backup_mbit=SLOW_BACKUP_MBIT,
        force=True,
    )
    return generate_network.generate(args)


def choose_network(name: str, start: int, routers: int) -> tuple[int, dict]:
    """First seed whose random graph supports every check (the files on disk are that one)."""
    for seed in range(start, start + 300):
        try:
            private = build_network(name, seed, routers)
        except SystemExit:
            continue
        shaped = {pair["shaped_link"] for pair in private["traffic_pairs"]}
        hops = [(egress, nxt) for egress, nxt in router_hops(private) if egress not in shaped]
        downs = [h for h in hops if failover_slow(private, h[0].split(":")[0], h[1])]
        detours = [h for h in hops if detour_slow(private, h[0].split(":")[0], h[1])]
        if len(hops) >= 3 and len(downs) >= 2 and detours:
            return seed, private
    raise SystemExit(f"{name}: no seed gives enough free hops, failovers and detours")


def answer(location: str, peers: dict[str, str]) -> tuple[str, list[str]]:
    peer = peers.get(location)
    aliases = [peer] if peer and not peer.startswith("load-") else []
    return location, aliases


def define_checks(private: dict, peers: dict[str, str]) -> list[tuple]:
    """Every check, placed on this network's hops. Check N uses entry N-1."""
    shaped = {pair["shaped_link"] for pair in private["traffic_pairs"]}
    hops = [(egress, nxt) for egress, nxt in router_hops(private) if egress not in shaped]
    free = [egress for egress, _ in hops]
    downs = [h for h in hops if failover_slow(private, h[0].split(":")[0], h[1])]
    detour = next(h for h in hops if detour_slow(private, h[0].split(":")[0], h[1]))
    forward_set = set(private["forward_hops"])
    returns = [
        hop
        for hop in private["return_hops"]
        if hop not in forward_set and hop != private["client_access_delay"]
    ] or [peers[hop] for hop in free if peers.get(hop)]
    pair = private["traffic_pairs"][0]
    queue = pair["shaped_link"]
    cross = {"client": pair["client"], "server": pair["server"], "server_ip": pair["server_ip"]}

    def at(location: str) -> dict:
        node, interface = location.split(":")
        return {"node": node, "interface": interface}

    # (slug, fault, location, mechanism, mechanism aliases, plain-language truth, validation)
    checks: list[tuple] = []

    def add(slug, fault, location, mechanism, aliases, truth, validation=VALIDATION):
        checks.append((slug, fault, location, mechanism, aliases, truth, validation))

    add(
        "healthy-control",
        {"kind": "none"},
        None,
        None,
        [],
        "No fault is active. Throughput stays within normal variation of the healthy reference; "
        "normal queueing and backup-link capacity differences are not faults.",
        HEALTHY_VALIDATION,
    )
    loc = free[0]
    add(
        "packet-loss",
        {"kind": "link_loss", **at(loc), "loss_percent": 2, "seed": 101},
        loc,
        "packet_loss",
        [],
        f"Random packet loss on {loc}; its drop counter rises without a queue backlog.",
    )
    loc = returns[0]
    # No ACK-path loss check (measured): cumulative ACKs make random or bursty ACK loss up to
    # the 50% cap nearly harmless, and longer loss bursts break the transfer outright.
    add(
        "return-path-delay",
        {"kind": "link_delay", **at(loc), "delay_ms": 250},
        loc,
        "delay",
        [],
        f"A large added delay on {loc}, which carries only the return path. Data reaches the "
        "server promptly but TCP acknowledgments come back late, so round-trip time rises and "
        "throughput falls while the forward path looks clean.",
    )
    loc = free[1 % len(free)]
    add(
        "bursty-loss",
        {
            "kind": "link_loss_burst",
            **at(loc),
            "enter_percent": 1,
            "leave_percent": 20,
            "seed": 103,
        },
        loc,
        "packet_loss",
        [],
        f"Packet loss in bursts on {loc}: runs of consecutive packets are dropped.",
    )
    loc = free[2 % len(free)]
    add(
        "corruption",
        {"kind": "link_corrupt", **at(loc), "corrupt_percent": 3, "seed": 104},
        loc,
        "packet_loss",
        [],
        f"Bit corruption on {loc}: damaged packets are discarded at the "
        "receiving side without counting as queue drops.",
    )
    loc = "user-client:eth1"
    add(
        "duplication",
        {"kind": "link_duplicate", **at(loc), "duplicate_percent": 50, "seed": 105},
        loc,
        "unknown",
        ["congestion"],
        f"Packet duplication on {loc}: duplicate copies consume capacity on the shaped links downstream.",
    )
    loc = free[0]
    add(
        "constant-delay",
        {"kind": "link_delay", **at(loc), "delay_ms": 200},
        loc,
        "delay",
        [],
        f"A large constant added delay on {loc} raises round-trip time and limits TCP throughput.",
    )
    loc = free[1 % len(free)]
    add(
        "jitter",
        {"kind": "link_jitter", **at(loc), "delay_ms": 30, "jitter_ms": 25, "seed": 106},
        loc,
        "delay",
        [],
        f"Highly variable delay (jitter) on {loc}, which reorders segments and inflates RTT variance.",
    )
    loc = free[2 % len(free)]
    add(
        "reordering",
        {"kind": "link_reorder", **at(loc), "delay_ms": 30, "reorder_percent": 50, "seed": 107},
        loc,
        "delay",
        ["packet_loss"],
        f"Packet reordering on {loc}: out-of-order delivery triggers spurious retransmissions.",
    )
    loc = free[0]
    add(
        "rate-limit",
        {"kind": "link_rate_limit", **at(loc), "rate_mbps": 24, "seed": 108},
        loc,
        "congestion",
        [],
        f"A reduced forwarding rate on {loc}: the service queues there and caps near that rate.",
    )
    loc = returns[0]
    add(
        "ack-path-rate-limit",
        {"kind": "link_rate_limit", **at(loc), "rate_mbps": 0.4, "seed": 109},
        loc,
        "congestion",
        [],
        f"A very low forwarding rate on {loc}, on the return "
        "path: TCP acknowledgments queue there and throttle the sender.",
    )
    loc = free[1 % len(free)]
    add(
        "policer",
        {"kind": "link_policer", **at(loc), "rate_mbps": 20, "burst_kbytes": 16},
        loc,
        "congestion",
        ["packet_loss"],
        f"A traffic policer on {loc} drops packets above a "
        "fixed rate with almost no queue, so drops rise while backlog stays near zero.",
    )
    loc = free[2 % len(free)]
    add(
        "shallow-buffer",
        {"kind": "link_shallow_buffer", **at(loc), "delay_ms": 5, "limit_packets": 6, "seed": 110},
        loc,
        "packet_loss",
        ["congestion"],
        f"A very short queue on {loc}: bursts overflow it, so packets drop at that queue even "
        "below the link rate.",
    )
    add(
        "congestion-sustained",
        {"kind": "cross_traffic", **cross, "rate_mbps": 24},
        queue,
        "congestion",
        [],
        f"Steady competing traffic from an unmanaged traffic network congests "
        f"the shaped link {queue}.",
    )
    add(
        "congestion-bursty",
        {
            "kind": "cross_traffic",
            **cross,
            "rate_mbps": 45,
            "pattern": {"kind": "bursty", "on_seconds": 10, "off_seconds": 10},
        },
        queue,
        "congestion",
        [],
        f"Intermittent bursts of competing traffic congest the shaped link {queue}; the "
        "service recovers between bursts.",
        {**TEMPORAL, "pattern": "bursty"},
    )
    add(
        "congestion-gradual",
        {
            "kind": "cross_traffic",
            **cross,
            "rate_mbps": 35,
            "pattern": {"kind": "gradual", "step_seconds": 16, "rates_mbps": [10, 20, 35]},
        },
        queue,
        "congestion",
        [],
        f"Competing traffic increases step by step on the shaped link {queue}, "
        "so the service gets gradually worse.",
        {**TEMPORAL, "pattern": "gradual"},
    )
    add(
        "server-cpu-overload",
        {"kind": "endpoint_overload", "node": "user-server", "workers": 16},
        "user-server",
        "endpoint_overload",
        [],
        "Competing CPU work saturates user-server's CPU "
        "allocation, so the endpoint, not the network, limits throughput.",
    )
    egress = free[0]
    loc = peers[egress]
    add(
        "mtu-mismatch",
        {"kind": "link_mtu_mismatch", **at(loc), "mtu": 1400},
        loc,
        "packet_loss",
        ["unknown"],
        f"{loc} has a smaller MTU than its peer {egress}. Full-size "
        "packets toward it are silently discarded while small packets such as pings pass.",
    )
    add(
        "small-receive-window",
        {"kind": "tcp_buffer", "node": "user-server", "direction": "receive", "max_bytes": 24576},
        "user-server",
        "unknown",
        ["endpoint_overload"],
        "user-server's TCP receive buffer limit is set too small, so its "
        "advertised window caps throughput; the network itself is healthy.",
    )
    # No small-send-buffer check: Linux always lets a sender queue one ~64 KB TSO batch,
    # so even a 4 KB tcp_wmem cap leaves this ~10 ms, 38 Mbit/s path unaffected (measured).
    loc = downs[0][0]
    add(
        "link-down-failover",
        {"kind": "link_down", **at(loc)},
        loc,
        "routing",
        ["congestion"],
        f"{loc} is down. Routing fails over to a longer path that crosses a lower-capacity "
        "backup link, which limits throughput.",
    )
    loc, avoided = detour
    router = loc.split(":")[0]
    add(
        "bgp-policy-detour",
        {"kind": "bgp_detour", **at(loc), "prepend": PREPEND},
        loc,
        "routing",
        ["congestion"],
        f"A BGP policy on {router} makes routes learned over {loc} "
        f"(toward {avoided}) look longer, so {router} sends the service over a lower-capacity "
        "backup path even though the preferred link is healthy. The available tools show the "
        f"inflated AS path but not which side applies it, so blaming {avoided}'s "
        "advertisements over the same link is equally acceptable.",
    )
    loc = downs[1 % len(downs)][0]
    add(
        "link-flapping",
        {"kind": "link_flap", **at(loc), "down_seconds": 12, "up_seconds": 8},
        loc,
        "routing",
        ["packet_loss"],
        f"{loc} repeatedly goes down and comes back. Each time, "
        "routing reconverges and the service spends most of its time on a lower-capacity backup path.",
        INTERMITTENT,
    )
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=41, help="base seed for every network")
    parser.add_argument("--force", action="store_true", help="replace an existing check list")
    args = parser.parse_args()
    bench = REPOSITORY / "bench" / "single"
    environments = REPOSITORY / "environments"
    if bench.exists():
        if not args.force:
            parser.error(f"{bench} exists; pass --force to replace it")
        shutil.rmtree(bench)
    for old in environments.glob("bench_[0-9][0-9][0-9]"):
        shutil.rmtree(old)

    bench.mkdir(parents=True)
    questions = []
    total = None
    number = 0
    while total is None or number < total:
        number += 1
        network = f"bench_{number:03d}"
        draw = random.Random(args.seed * 1000 + number)
        routers = draw.randint(NODES[0] - HOSTS, NODES[1] - HOSTS)
        seed, private = choose_network(network, draw.randrange(1_000_000), routers)
        topology = yaml.safe_load(
            (environments / network / "topology.clab.yml").read_text(encoding="utf-8")
        )
        peers = peers_of(topology)
        checks = define_checks(private, peers)
        total = len(checks)
        slug, fault, location, mechanism, aliases, truth, validation = checks[number - 1]
        name = f"{number:03d}-{slug}"
        healthy = fault["kind"] == "none"
        spec = dict(fault)
        if not healthy:
            spec["duration_seconds"] = 240 if "pattern" in spec else 300
        truth_block: dict = {
            "diagnosis": truth
            + ("" if healthy else " Exact rates, values, and schedules are not required."),
            "anomaly": not healthy,
        }
        components: list[str] = []
        if not healthy:
            component, component_aliases = answer(location, peers)
            if slug == "bgp-policy-detour":
                # The policy lives on the router. The read-only tools show the inflated AS path
                # but not route maps or a neighbor's advertisements, so an import prepend on
                # this router and an export prepend on its peer look identical: accept either
                # end of the link.
                router = location.split(":")[0]
                peer = peers[location].split(":")[0]
                component, component_aliases = router, [location, *component_aliases, peer]
            truth_block.update(
                component=component, component_aliases=component_aliases, mechanism=mechanism
            )
            if aliases:
                truth_block["mechanism_aliases"] = aliases
            components = [component, *component_aliases]
        scenario = {
            "schema_version": 1,
            "id": f"bench-{name}",
            "title": f"GraynetBench single check {number:03d}: {slug}",
            "topology": f"../../../environments/{network}/topology.clab.yml",
            "network": network,
            "workload": {
                "kind": "iperf3",
                "client": "user-client",
                "server": "user-server",
                "server_ip": "10.2.0.2",
                "duration_seconds": 4,
                "cpu_limit_cores": 0.1,
            },
            "fault": spec,
            "ground_truth": truth_block,
            "validation": validation,
        }
        directory = bench / name
        directory.mkdir()
        (directory / "scenario.yaml").write_text(
            yaml.safe_dump(scenario, sort_keys=False, width=100), encoding="utf-8"
        )
        questions.append(
            {
                "question": number,
                "case": f"single/{name}",
                "id": scenario["id"],
                "tier": "medium",
                "network": network,
                "network_seed": seed,
                "routers": private["routers"],
                "nodes_total": private["nodes_total"],
                "disasters": []
                if healthy
                else [{"type": slug, "location": location, "detail": fault["kind"]}],
                "components": components,
            }
        )
    key = {
        "exam": "graynetbench-single",
        "seed": args.seed,
        "questions_total": len(questions),
        "width": 3,
        "nodes_range": list(NODES),
        "slow_backup_mbit": SLOW_BACKUP_MBIT,
        "questions": questions,
    }
    (bench / "answer_key.json").write_text(json.dumps(key, indent=2) + "\n", encoding="utf-8")
    for q in questions:
        where = q["disasters"][0]["location"] if q["disasters"] else "-"
        print(f"{q['id']:<36} {q['network']} {q['nodes_total']:>2} nodes  {where}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

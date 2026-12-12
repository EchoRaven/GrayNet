"""Generate a seeded, randomized multi-hop BGP network profile for GrayNet.

The output directory under environments/ contains a Containerlab topology, FRR
configurations, the network profile, and the public operator context. Every
router is its own AS and peers over eBGP on every link. Best paths are made
deterministic (shortest AS path, then lowest peer router ID), so the generator
can predict the forwarding path that the backend later verifies on the live lab.

A private generator.json records the service path and shaped links for case
authoring. It is never part of the agent's input.
"""

import argparse
import json
import math
import random
import shutil
from collections import deque
from pathlib import Path

import yaml

REPOSITORY = Path(__file__).resolve().parents[1]
FRR_IMAGE = "quay.io/frrouting/frr:10.4.1"
HOST_IMAGE = "graynet-host:0.1"
MAX_DEGREE = 5
QUEUE_RATE_MBIT = 40
SIDE_RATE_MBIT = 60


def build_graph(rng: random.Random, count: int, extra_ratio: float) -> list[tuple[int, int]]:
    """A random geometric mesh: Euclidean MST plus short redundant chords."""
    points = [(rng.random(), rng.random()) for _ in range(count)]

    def distance(a: int, b: int) -> float:
        return math.dist(points[a], points[b])

    edges: set[tuple[int, int]] = set()
    degree = [0] * count
    connected = {0}
    while len(connected) < count:
        best = min(
            (distance(a, b), a, b)
            for a in connected
            for b in range(count)
            if b not in connected and degree[a] < MAX_DEGREE - 1
        )
        _, a, b = best
        edges.add((min(a, b), max(a, b)))
        degree[a] += 1
        degree[b] += 1
        connected.add(b)
    candidates = sorted(
        (distance(a, b), a, b)
        for a in range(count)
        for b in range(a + 1, count)
        if (a, b) not in edges
    )
    target = int(count * extra_ratio)
    for _, a, b in candidates:
        if target <= 0:
            break
        # Leave one port per router free for hosts and traffic networks.
        if degree[a] < MAX_DEGREE - 1 and degree[b] < MAX_DEGREE - 1 and rng.random() < 0.6:
            edges.add((a, b))
            degree[a] += 1
            degree[b] += 1
            target -= 1
    return sorted(edges)


FAMILIES = ("mesh", "leafspine", "tree", "ring", "scalefree")


def _edge(a: int, b: int) -> tuple[int, int]:
    return (min(a, b), max(a, b))


def build_leafspine(rng: random.Random, count: int) -> list[tuple[int, int]]:
    """Multi-pod data-center Clos: two super-spine planes, pods of two spines and leaves."""
    if count < 10:
        raise SystemExit("a leaf-spine fabric needs at least 10 routers")
    supers = [0, 1]
    edges: set[tuple[int, int]] = set()
    node = 2
    pods: list[list[int]] = []
    while node < count:
        leaves = rng.randint(2, 5)
        if count - node - 2 - leaves < 4:  # Fold a too-small remainder into this pod.
            leaves = count - node - 2
        spines = [node, node + 1]
        members = list(range(node + 2, node + 2 + leaves))
        for plane, spine in enumerate(spines):
            edges.add(_edge(spine, supers[plane]))
            for leaf in members:
                edges.add(_edge(spine, leaf))
        pods.append(members)
        node += 2 + leaves
    if len(pods) < 2:
        raise SystemExit("a leaf-spine fabric needs at least two pods")
    return sorted(edges)


def build_tree(rng: random.Random, count: int) -> list[tuple[int, int]]:
    """Campus hierarchy: two linked cores, then levels whose nodes are dual-homed upward."""
    fanout = rng.choice([2, 3])
    edges = {(0, 1)}
    previous = [0, 1]
    node = 2
    while node < count:
        size = min(len(previous) * fanout, count - node)
        level = list(range(node, node + size))
        for i, child in enumerate(level):
            first = (i * len(previous)) // size
            edges.add(_edge(child, previous[first]))
            edges.add(_edge(child, previous[(first + 1) % len(previous)]))
        previous, node = level, node + size
    return sorted(edges)


def build_ring(rng: random.Random, count: int) -> list[tuple[int, int]]:
    """Metro rings: one ring when small, otherwise a core ring with access rings."""
    if count <= 16:
        return sorted(_edge(i, (i + 1) % count) for i in range(count))
    core = max(4, round(math.sqrt(count / 2)))
    edges = {_edge(i, (i + 1) % core) for i in range(core)}
    node, anchor = core, 0
    while node < count:
        size = min(rng.randint(3, 6), count - node)
        chain = [anchor % core, *range(node, node + size), (anchor + 1) % core]
        edges.update(_edge(a, b) for a, b in zip(chain, chain[1:], strict=False))
        node += size
        anchor += 1
    return sorted(edges)


def build_scalefree(rng: random.Random, count: int) -> list[tuple[int, int]]:
    """Preferential attachment (two links per new router): a few busy hub routers."""
    edges = {(0, 1), (0, 2), (1, 2)}
    targets = [0, 0, 1, 1, 2, 2]
    for node in range(3, count):
        chosen: set[int] = set()
        while len(chosen) < 2:
            chosen.add(rng.choice(targets))
        for other in chosen:
            edges.add(_edge(node, other))
            targets += [node, other]
    return sorted(edges)


def build_family(
    rng: random.Random, family: str, count: int, extra_ratio: float
) -> list[tuple[int, int]]:
    if family == "mesh":
        edges = set(build_graph(rng, count, extra_ratio))
        # Large backbones also have long-haul express links; without them a geometric
        # mesh's diameter grows like sqrt(n) (about 40 hops at 200 routers).
        for _ in range(count // 12 if count > 40 else 0):
            a, b = rng.sample(range(count), 2)
            edges.add(_edge(a, b))
        return sorted(edges)
    builders = {
        "leafspine": build_leafspine,
        "tree": build_tree,
        "ring": build_ring,
        "scalefree": build_scalefree,
    }
    if family not in builders:
        raise ValueError(f"unknown topology family {family!r}")
    return builders[family](rng, count)


def distances(count: int, adjacency: dict[int, list[int]]) -> list[list[int]]:
    table = []
    for source in range(count):
        dist = [-1] * count
        dist[source] = 0
        queue = deque([source])
        while queue:
            node = queue.popleft()
            for neighbor in adjacency[node]:
                if dist[neighbor] < 0:
                    dist[neighbor] = dist[node] + 1
                    queue.append(neighbor)
        table.append(dist)
    return table


def best_path(source: int, target: int, adjacency, dist) -> list[int]:
    """Shortest AS path; ties use the lowest peer router ID (index order)."""
    path = [source]
    node = source
    while node != target:
        node = min(n for n in adjacency[node] if dist[n][target] == dist[node][target] - 1)
        path.append(node)
    return path


def generate(args: argparse.Namespace) -> dict:
    rng = random.Random(args.seed)
    count = args.routers
    family = getattr(args, "family", "mesh")
    edges = build_family(rng, family, count, args.extra_links)
    adjacency: dict[int, list[int]] = {i: [] for i in range(count)}
    for a, b in edges:
        adjacency[a].append(b)
        adjacency[b].append(a)
    dist = distances(count, adjacency)
    names = [f"r{i + 1:02d}" for i in range(count)]
    router_id = [f"10.255.0.{i + 1}" for i in range(count)]
    asn = [65001 + i for i in range(count)]

    interfaces: dict[str, list[dict]] = {name: [] for name in names}
    link_records = []

    def add_interface(node: str, address: str, prefix: str, peer: str) -> str:
        name = f"eth{len(interfaces[node]) + 1}"
        interfaces[node].append({"name": name, "address": address, "prefix": prefix, "peer": peer})
        return name

    for index, (a, b) in enumerate(edges):
        subnet = f"10.{200 + index // 64}.{(index % 64) * 4}"
        left = add_interface(names[a], f"{subnet}.1", f"{subnet}.0/30", names[b])
        right = add_interface(names[b], f"{subnet}.2", f"{subnet}.0/30", names[a])
        link_records.append(
            {
                "a": names[a],
                "a_if": left,
                "a_ip": f"{subnet}.1",
                "b": names[b],
                "b_if": right,
                "b_ip": f"{subnet}.2",
                "prefix": f"{subnet}.0/30",
            }
        )

    # The service crosses the network: choose the most distant router pair.
    longest = max(dist[a][b] for a in range(count) for b in range(count))
    pairs = [(a, b) for a in range(count) for b in range(a + 1, count) if dist[a][b] == longest]
    client_router, server_router = rng.choice(pairs)
    if rng.random() < 0.5:
        client_router, server_router = server_router, client_router
    forward = best_path(client_router, server_router, adjacency, dist)
    reverse = best_path(server_router, client_router, adjacency, dist)
    if len(forward) - 1 < args.pairs + 2:
        raise SystemExit(
            "service path is too short for the requested traffic pairs; change the seed"
        )

    def link_between(a: int, b: int) -> dict:
        for link in link_records:
            if {link["a"], link["b"]} == {names[a], names[b]}:
                return link
        raise KeyError((a, b))

    def egress(a: int, b: int) -> tuple[str, str, str]:
        """(node, interface, next-hop address) for traffic from router a to b."""
        link = link_between(a, b)
        if link["a"] == names[a]:
            return link["a"], link["a_if"], link["b_ip"]
        return link["b"], link["b_if"], link["a_ip"]

    hops = list(zip(forward, forward[1:], strict=False))
    # Shaped links sit on the service path: the profile queue in the middle and
    # side shapers spread across the rest, each with its own traffic pair.
    queue_hop = len(hops) // 2
    others = [i for i in range(len(hops)) if i != queue_hop]
    step = max(1, len(others) // max(1, args.pairs - 1))
    side_hops = others[::step][: args.pairs - 1]
    shaped = [queue_hop, *side_hops]

    hosts: dict[str, dict] = {}

    def attach_host(name: str, router: int, lan: str, managed: bool) -> None:
        router_if = add_interface(names[router], f"{lan}.1", f"{lan}.0/24", name)
        hosts[name] = {
            "router": names[router],
            "router_if": router_if,
            "address": f"{lan}.2",
            "gateway": f"{lan}.1",
            "managed": managed,
        }

    attach_host("user-client", client_router, "10.1.0", True)
    attach_host("user-server", server_router, "10.2.0", True)
    traffic_pairs = []
    for k, hop in enumerate(shaped):
        upstream, downstream = hops[hop]
        client = "load-client" if k == 0 else f"load-client{k + 1}"
        server = "load-server" if k == 0 else f"load-server{k + 1}"
        attach_host(client, upstream, f"10.3.{k}", False)
        attach_host(server, downstream, f"10.4.{k}", False)
        node, interface, _ = egress(upstream, downstream)
        traffic_pairs.append(
            {
                "client": client,
                "server": server,
                "server_ip": f"10.4.{k}.2",
                "interface": "eth1",
                "shaped_link": f"{node}:{interface}",
                "rate_mbit": QUEUE_RATE_MBIT if k == 0 else SIDE_RATE_MBIT,
            }
        )

    output = REPOSITORY / "environments" / args.name
    if output.exists():
        if not args.force:
            raise SystemExit(f"{output} exists; pass --force to replace it")
        shutil.rmtree(output)
    (output / "frr").mkdir(parents=True)
    shared = REPOSITORY / "environments" / "two_path" / "frr"
    for name in ("daemons", "vtysh.conf"):
        shutil.copyfile(shared / name, output / "frr" / name)

    shapers = {pair["shaped_link"]: pair["rate_mbit"] for pair in traffic_pairs}
    on_path = {
        frozenset((a, b))
        for path in (forward, reverse)
        for a, b in zip(path, path[1:], strict=False)
    }
    slow_links = []
    if getattr(args, "slow_backup_mbit", None):
        # Thin backup capacity: a routing failover off the service path is slower.
        for link in link_records:
            pair = frozenset((names.index(link["a"]), names.index(link["b"])))
            if pair in on_path:
                continue
            for node, interface in ((link["a"], link["a_if"]), (link["b"], link["b_if"])):
                shapers[f"{node}:{interface}"] = args.slow_backup_mbit
                slow_links.append(f"{node}:{interface}")
    client_access = (names[client_router], hosts["user-client"]["router_if"])
    nodes = {}
    for i, name in enumerate(names):
        exec_lines = [
            f"ip addr add {item['address']}/{item['prefix'].split('/')[1]} dev {item['name']}"
            for item in interfaces[name]
        ]
        exec_lines.append("sysctl -w net.ipv4.ip_forward=1")
        for item in interfaces[name]:
            label = f"{name}:{item['name']}"
            if label in shapers:
                exec_lines.append(
                    f"tc qdisc replace dev {item['name']} root tbf rate {shapers[label]}mbit "
                    "burst 64kb latency 100ms"
                )
            if (name, item["name"]) == client_access:
                # Fixed healthy propagation delay, as in the two-path profile.
                exec_lines.append(
                    f"tc qdisc replace dev {item['name']} root netem delay 10ms limit 10000"
                )
        nodes[name] = {
            "kind": "linux",
            "image": FRR_IMAGE,
            "binds": [
                "frr/daemons:/etc/frr/daemons:ro",
                f"frr/{name}.conf:/etc/frr/frr.conf:ro",
                "frr/vtysh.conf:/etc/frr/vtysh.conf:ro",
            ],
            "exec": exec_lines,
        }
        peers = [
            (item["address"], item["peer"]) for item in interfaces[name] if item["peer"] in names
        ]
        lines = [
            "frr version 10.4.1",
            "frr defaults traditional",
            f"hostname {name}",
            "log stdout",
            "!",
            f"router bgp {asn[i]}",
            f" bgp router-id {router_id[i]}",
            " no bgp ebgp-requires-policy",
            " bgp bestpath compare-routerid",
            " timers bgp 3 9",
        ]
        for address, peer in peers:
            peer_index = names.index(peer)
            peer_ip = next(item["address"] for item in interfaces[peer] if item["peer"] == name)
            del address
            lines += [
                f" neighbor {peer_ip} remote-as {asn[peer_index]}",
                f" neighbor {peer_ip} timers connect 5",
                f" neighbor {peer_ip} advertisement-interval 0",
            ]
        lines += [" !", " address-family ipv4 unicast"]
        lines += [f"  network {item['prefix']}" for item in interfaces[name]]
        lines += ["  maximum-paths 1", " exit-address-family", "!", ""]
        (output / "frr" / f"{name}.conf").write_text("\n".join(lines), encoding="utf-8")
    for name, host in hosts.items():
        nodes[name] = {
            "kind": "linux",
            "image": HOST_IMAGE,
            "exec": [
                f"ip addr add {host['address']}/24 dev eth1",
                f"ip route replace default via {host['gateway']}",
            ],
        }
    links = [
        {"endpoints": [f"{link['a']}:{link['a_if']}", f"{link['b']}:{link['b_if']}"]}
        for link in link_records
    ]
    links += [
        {"endpoints": [f"{name}:eth1", f"{host['router']}:{host['router_if']}"]}
        for name, host in hosts.items()
    ]
    topology = {
        "name": f"graynet-{args.name.replace('_', '-')}",
        "topology": {"nodes": nodes, "links": links},
    }
    (output / "topology.clab.yml").write_text(
        yaml.safe_dump(topology, sort_keys=False), encoding="utf-8"
    )

    routes = {}
    for a, b in zip(forward, forward[1:], strict=False):
        node, interface, via = egress(a, b)
        routes[f"forward_{node}"] = {
            "node": node,
            "destination": "10.2.0.2",
            "via": via,
            "interface": interface,
        }
    for a, b in zip(reverse, reverse[1:], strict=False):
        node, interface, via = egress(a, b)
        routes[f"return_{node}"] = {
            "node": node,
            "destination": "10.1.0.2",
            "via": via,
            "interface": interface,
        }
    for k, hop in enumerate(shaped):
        upstream, downstream = hops[hop]
        node, interface, via = egress(upstream, downstream)
        routes[f"load{k + 1}_{node}"] = {
            "node": node,
            "destination": traffic_pairs[k]["server_ip"],
            "via": via,
            "interface": interface,
        }
    queue_node, queue_interface = traffic_pairs[0]["shaped_link"].split(":")
    addresses = sorted(
        {item["address"] for name in names for item in interfaces[name]}
        | {hosts["user-client"]["address"], hosts["user-server"]["address"]},
        key=lambda value: tuple(int(part) for part in value.split(".")),
    )
    profile = {
        "schema_version": 1,
        "data_plane_mtu": 1500,
        "endpoint_cpu_affinity": "single_cpu",
        "managed_nodes": {
            **{name: "router" for name in names},
            "user-client": "host",
            "user-server": "host",
        },
        "public_addresses": addresses,
        "bgp_peers": {
            name: [
                next(
                    item["address"]
                    for item in interfaces[item_peer["peer"]]
                    if item["peer"] == name
                )
                for item_peer in interfaces[name]
                if item_peer["peer"] in names
            ]
            for name in names
        },
        "routes": routes,
        "queue": {"node": queue_node, "interface": queue_interface, "kind": "tbf"},
        "background": {
            key: traffic_pairs[0][key] for key in ("client", "server", "server_ip", "interface")
        },
        "extra_background": [
            {
                **{key: pair[key] for key in ("client", "server", "server_ip", "interface")},
                "queue": dict(
                    zip(("node", "interface"), pair["shaped_link"].split(":"), strict=True)
                ),
            }
            for pair in traffic_pairs[1:]
        ],
    }
    (output / "network.yaml").write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")

    rows = [
        f"| {link['a']}:{link['a_if']} | {link['a_ip']}/30 | {link['b']}:{link['b_if']} | {link['b_ip']}/30 |"
        for link in link_records
    ]
    attachments = [
        f"| {host['router']}:{host['router_if']} | {host['gateway']}/24 | "
        + (
            f"{name}:eth1 | {host['address']}/24 |"
            if host["managed"]
            else "unmanaged traffic network | |"
        )
        for name, host in hosts.items()
    ]
    context = f"""# Network operations context

The managed network has {count} FRR routers (`{names[0]}` to `{names[-1]}`) and two Linux hosts,
`user-client` and `user-server`. The service sends TCP traffic from `10.1.0.2` to `10.2.0.2`.
`user-client` attaches to `{names[client_router]}` and `user-server` attaches to `{names[server_router]}`.

Under the standard single-flow workload, healthy throughput is normally approximately {QUEUE_RATE_MBIT} Mbps.
The service expects throughput to remain within 20% of its measured healthy reference under the same workload.
Compare repeated samples to distinguish degradation from normal variation.
Idle ping RTT is normally approximately 10 ms.
The standard TCP workload can increase RTT and queue occupancy during normal operation.
Backbone link capacities differ, and several unmanaged traffic networks share the backbone.
Interface counters still show their traffic.

Use `healthy_reference` to compare measurements under the same workload.
Compare idle ping RTT with idle ping RTT, and loaded TCP RTT with loaded TCP RTT.
Do not use idle RTT as a target for loaded latency.
An established routing session or successful ping alone does not establish acceptable service performance.

Every router is its own BGP autonomous system (AS 65001 for `{names[0]}` through AS {asn[-1]} for `{names[-1]}`).
Routers peer over eBGP on every backbone link. Best paths use the shortest AS path, and ties
prefer the peer with the lowest router ID. The forward and return paths need not be the same.
Multiple problems can be present at the same time. Report every cause you can support.

## Backbone links

| Endpoint | Address | Endpoint | Address |
| --- | --- | --- | --- |
{chr(10).join(rows)}

## Edge attachments

| Router interface | Address | Attached | Address |
| --- | --- | --- | --- |
{chr(10).join(attachments)}

Identify an affected component with a device/interface identifier, such as `{names[0]}:eth1`.
You can also identify a link by its two endpoints.
Do not change network configuration.
This task is diagnosis only.
Describe each mechanism in plain language and cite observations from the investigation.
"""
    (output / "environment.md").write_text(context, encoding="utf-8")
    (output / "incident.md").write_text(
        "Users report poor throughput from the client network to the server network. "
        "Basic connectivity is working.\n",
        encoding="utf-8",
    )
    private = {
        "seed": args.seed,
        "family": family,
        "routers": count,
        "links": len(edges),
        "nodes_total": count + len(hosts),
        "service_forward_path": [names[i] for i in forward],
        "service_return_path": [names[i] for i in reverse],
        "forward_hops": [
            ":".join(egress(a, b)[:2]) for a, b in zip(forward, forward[1:], strict=False)
        ],
        "return_hops": [
            ":".join(egress(a, b)[:2]) for a, b in zip(reverse, reverse[1:], strict=False)
        ],
        "traffic_pairs": traffic_pairs,
        "client_access_delay": ":".join(client_access),
        "slow_backup_links": slow_links,
        "slow_backup_mbit": getattr(args, "slow_backup_mbit", None),
        "edges": [[names[a], names[b]] for a, b in edges],
        "off_path_links": [
            f"{link['a']}:{link['a_if']}"
            for link in link_records
            if link["a"] not in {names[i] for i in forward + reverse}
            and link["b"] not in {names[i] for i in forward + reverse}
        ],
    }
    (output / "generator.json").write_text(json.dumps(private, indent=2) + "\n", encoding="utf-8")
    return private


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="large_mesh", help="environment directory name")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--routers", type=int, default=40)
    parser.add_argument("--pairs", type=int, default=4, help="cross-traffic controller pairs")
    parser.add_argument("--extra-links", type=float, default=0.5, help="chords per router")
    parser.add_argument("--family", choices=FAMILIES, default="mesh", help="topology family")
    parser.add_argument(
        "--slow-backup-mbit", type=int, help="shape links off the service path to this rate"
    )
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if not 4 <= args.routers <= 250 or not 1 <= args.pairs <= 6:
        parser.error("routers must be 4..250 and pairs 1..6")
    summary = generate(args)
    print(json.dumps({key: summary[key] for key in ("routers", "links", "nodes_total")}))
    print("forward:", " -> ".join(summary["service_forward_path"]))
    print("return: ", " -> ".join(summary["service_return_path"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

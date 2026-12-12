"""Build GraynetBench: 200 diagnosis questions, each on its own random network.

Tiers (easy to hard):

    L0  20  healthy: 10 clean networks, 10 with harmless decoys (off-path loss, light traffic)
    L1  63  one fault: 21 fault types x 3, each copy on a different family and size
    L2  54  two simultaneous faults
    L3  43  three to five simultaneous faults
    L4  20  hardest: routing failover or flapping, or intermittent mixes, plus decoys

Every question gets its own network from one of five topology families (mesh,
leafspine, tree, ring, scalefree) and one of four size bins (8-15, 16-40,
41-90, 91-200 nodes in total), balanced within each tier. A network is only
accepted when its predicted routes support every fault the question places on it.

The 22 checks of bench/single (one healthy, 21 single faults) are included as they are:
each takes the place of an L0 or L1 question of the same type and keeps its own network.
The answer key marks them with "foundation".

Writes environments/gnb_NNN/, bench/graynetbench/NNN-<label>/scenario.yaml and
a private bench/graynetbench/answer_key.json that scripts/run_exam.py scores:

    python scripts/generate_graynetbench.py --seed 2027 --force
    sudo .venv/bin/python scripts/run_exam.py bench/graynetbench --auth-file ... --judge-model ...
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
from generate_bench import (  # noqa: E402
    HEALTHY_VALIDATION,
    INTERMITTENT,
    PREPEND,
    SLOW_BACKUP_MBIT,
    TEMPORAL,
    VALIDATION,
    detour_slow,
    failover_slow,
    graph,
    path_of,
    peers_of,
)

OUTPUT = "graynetbench"
TIERS = [("L0", 20), ("L1", 63), ("L2", 54), ("L3", 43), ("L4", 20)]
TIER_NAMES = {
    "L0": "healthy",
    "L1": "single fault",
    "L2": "two faults",
    "L3": "three to five faults",
    "L4": "hardest",
}
# (label, lowest and highest total node count, share of each tier)
BINS = [("XS", 8, 15, 0.2), ("S", 16, 40, 0.3), ("M", 41, 90, 0.3), ("L", 91, 200, 0.2)]
FAMILIES = generate_network.FAMILIES
MULTI = ["loss", "bursty_loss", "jitter", "reorder", "corrupt", "duplicate", "shallow_buffer"]
MULTI_RETURN = ["return_delay"]
# Questions validated live at seed 2027; foundation checks never take their place.
KEEP = {3, 25, 63, 75}


# --------------------------------------------------------------------------- network facts


def router_of(hop: str) -> str:
    return hop.split(":")[0]


def removed_path(private: dict, a: str, b: str) -> list[str] | None:
    """The predicted forward path after the a-b link goes down."""
    names, adjacency = graph(private["edges"])
    i, j = names.index(a), names.index(b)
    adjacency = {k: [n for n in v if {k, n} != {i, j}] for k, v in adjacency.items()}
    path = path_of(
        names.index(private["service_forward_path"][0]),
        names.index(private["service_forward_path"][-1]),
        adjacency,
    )
    return None if path is None else [names[k] for k in path]


def facts_of(private: dict, peers: dict[str, str], topology: dict) -> dict:
    shaped = {pair["shaped_link"] for pair in private["traffic_pairs"]}
    forward = private["forward_hops"]
    hops = list(zip(forward, private["service_forward_path"][1:], strict=True))
    free = [(hop, nxt) for hop, nxt in hops if hop not in shaped]
    queue = private["traffic_pairs"][0]["shaped_link"]
    queue_index = forward.index(queue)
    upstream = [hop for hop in forward[:queue_index] if hop not in shaped]
    forward_set = set(forward)
    returns = [
        hop
        for hop in private["return_hops"]
        if hop not in forward_set and hop != private["client_access_delay"]
    ]
    on_path = {
        frozenset((a, b))
        for path in (private["service_forward_path"], private["service_return_path"])
        for a, b in zip(path, path[1:], strict=False)
    }
    off_path = [
        link["endpoints"][0]
        for link in topology["topology"]["links"]
        if all(end.startswith("r") for end in link["endpoints"])
        and frozenset(router_of(end) for end in link["endpoints"]) not in on_path
    ]
    downs = [h for h in free if failover_slow(private, router_of(h[0]), h[1])]
    detours = [h for h in free if detour_slow(private, router_of(h[0]), h[1])]
    stable: dict[str, list[str]] = {}
    for hop, nxt in downs:
        path = removed_path(private, router_of(hop), nxt)
        edges = {(a, b) for a, b in zip(path, path[1:], strict=False)} if path else set()
        stable[hop] = [h for h, n in free if h != hop and (router_of(h), n) in edges]
    return {
        "private": private,
        "peers": peers,
        "free": [hop for hop, _ in free],
        "upstream": [*upstream, "user-client:eth1"],
        "returns": returns,
        "off_path": off_path,
        "downs": downs,
        "detours": detours,
        "stable": stable,
        "pairs": private["traffic_pairs"],
    }


# --------------------------------------------------------------------------- fault catalog


def at(location: str) -> dict:
    node, interface = location.split(":")
    return {"node": node, "interface": interface}


def toward(location: str, facts: dict) -> str:
    peer = facts["peers"].get(location, "")
    return f"{location} toward {router_of(peer)}" if peer else location


def link_components(location: str, facts: dict) -> list[str]:
    peer = facts["peers"].get(location)
    return [location, *([peer] if peer and not peer.startswith("load-") else [])]


def cross(pair: dict) -> dict:
    return {"client": pair["client"], "server": pair["server"], "server_ip": pair["server_ip"]}


# Single-fault types: requirement on the network, then a builder.
def single_catalog() -> dict:
    def needs_free(n):
        return lambda f: len(f["free"]) >= n

    return {
        "packet-loss": needs_free(1),
        "return-path-delay": lambda f: bool(f["returns"]),
        "bursty-loss": needs_free(1),
        "corruption": needs_free(1),
        "duplication": lambda f: True,
        "constant-delay": needs_free(1),
        "jitter": needs_free(1),
        "reordering": needs_free(1),
        "rate-limit": needs_free(1),
        "ack-path-rate-limit": lambda f: bool(f["returns"]),
        "policer": needs_free(1),
        "shallow-buffer": needs_free(1),
        "congestion-sustained": lambda f: True,
        "congestion-bursty": lambda f: True,
        "congestion-gradual": lambda f: True,
        "server-cpu-overload": lambda f: True,
        "mtu-mismatch": needs_free(1),
        "small-receive-window": lambda f: True,
        "link-down-failover": lambda f: bool(f["downs"]),
        "bgp-policy-detour": lambda f: bool(f["detours"]),
        "link-flapping": lambda f: bool(f["downs"]),
    }


SINGLE_TYPES = list(single_catalog())


def build_single(slug: str, facts: dict, rng: random.Random) -> dict:
    """One fault with the validated single-check parameters."""
    free = facts["free"]
    pair = facts["pairs"][0]
    queue = pair["shaped_link"]
    seed = rng.randint(1, 9999)
    loc = rng.choice(free) if free else None
    r = {"validation": VALIDATION, "aliases": []}
    if slug == "packet-loss":
        r.update(
            fault={"kind": "link_loss", **at(loc), "loss_percent": 2, "seed": seed},
            location=loc,
            mechanism="packet_loss",
            truth=f"Random packet loss on {toward(loc, facts)}; its drop counter rises without "
            "a queue backlog.",
        )
    elif slug == "return-path-delay":
        loc = rng.choice(facts["returns"])
        r.update(
            fault={"kind": "link_delay", **at(loc), "delay_ms": 250},
            location=loc,
            mechanism="delay",
            truth=f"A large added delay on {toward(loc, facts)}, which carries only the return "
            "path: data arrives promptly but acknowledgments come back late, so RTT rises and "
            "throughput falls while the forward path looks clean.",
        )
    elif slug == "bursty-loss":
        r.update(
            fault={
                "kind": "link_loss_burst",
                **at(loc),
                "enter_percent": 1,
                "leave_percent": 20,
                "seed": seed,
            },
            location=loc,
            mechanism="packet_loss",
            truth=f"Packet loss in bursts on {toward(loc, facts)}: runs of consecutive packets "
            "are dropped.",
        )
    elif slug == "corruption":
        r.update(
            fault={"kind": "link_corrupt", **at(loc), "corrupt_percent": 3, "seed": seed},
            location=loc,
            mechanism="packet_loss",
            truth=f"Bit corruption on {toward(loc, facts)}: damaged packets are discarded at "
            "the receiving side without counting as queue drops.",
        )
    elif slug == "duplication":
        loc = "user-client:eth1"
        r.update(
            fault={"kind": "link_duplicate", **at(loc), "duplicate_percent": 50, "seed": seed},
            location=loc,
            mechanism="unknown",
            aliases=["congestion"],
            truth=f"Packet duplication on {loc}: duplicate copies consume capacity on the "
            "shaped links downstream.",
        )
    elif slug == "constant-delay":
        r.update(
            fault={"kind": "link_delay", **at(loc), "delay_ms": 200},
            location=loc,
            mechanism="delay",
            truth=f"A large constant added delay on {toward(loc, facts)} raises round-trip "
            "time and limits TCP throughput.",
        )
    elif slug == "jitter":
        r.update(
            fault={
                "kind": "link_jitter",
                **at(loc),
                "delay_ms": 30,
                "jitter_ms": 25,
                "seed": seed,
            },
            location=loc,
            mechanism="delay",
            truth=f"Highly variable delay (jitter) on {toward(loc, facts)}, which reorders "
            "segments and inflates RTT variance.",
        )
    elif slug == "reordering":
        r.update(
            fault={
                "kind": "link_reorder",
                **at(loc),
                "delay_ms": 30,
                "reorder_percent": 50,
                "seed": seed,
            },
            location=loc,
            mechanism="delay",
            aliases=["packet_loss"],
            truth=f"Packet reordering on {toward(loc, facts)}: out-of-order delivery triggers "
            "spurious retransmissions.",
        )
    elif slug == "rate-limit":
        r.update(
            fault={"kind": "link_rate_limit", **at(loc), "rate_mbps": 24, "seed": seed},
            location=loc,
            mechanism="congestion",
            truth=f"A reduced forwarding rate on {toward(loc, facts)}: the service queues there "
            "and caps near that rate.",
        )
    elif slug == "ack-path-rate-limit":
        loc = rng.choice(facts["returns"])
        r.update(
            fault={"kind": "link_rate_limit", **at(loc), "rate_mbps": 0.4, "seed": seed},
            location=loc,
            mechanism="congestion",
            truth=f"A very low forwarding rate on {toward(loc, facts)}, on the return path: "
            "TCP acknowledgments queue there and throttle the sender.",
        )
    elif slug == "policer":
        r.update(
            fault={"kind": "link_policer", **at(loc), "rate_mbps": 20, "burst_kbytes": 16},
            location=loc,
            mechanism="congestion",
            aliases=["packet_loss"],
            truth=f"A traffic policer on {toward(loc, facts)} drops packets above a fixed rate "
            "with almost no queue, so drops rise while backlog stays near zero.",
        )
    elif slug == "shallow-buffer":
        r.update(
            fault={
                "kind": "link_shallow_buffer",
                **at(loc),
                "delay_ms": 5,
                "limit_packets": 6,
                "seed": seed,
            },
            location=loc,
            mechanism="packet_loss",
            aliases=["congestion"],
            truth=f"A very short queue on {toward(loc, facts)}: bursts overflow it, so packets "
            "drop at that queue even below the link rate.",
        )
    elif slug == "congestion-sustained":
        r.update(
            fault={
                "kind": "cross_traffic",
                **cross(pair),
                "rate_mbps": round(pair["rate_mbit"] * 0.6),
            },
            location=queue,
            mechanism="congestion",
            truth=f"Steady competing traffic from an unmanaged traffic network congests the "
            f"shaped link {queue}.",
        )
    elif slug == "congestion-bursty":
        r.update(
            fault={
                "kind": "cross_traffic",
                **cross(pair),
                "rate_mbps": pair["rate_mbit"] + 5,
                "pattern": {"kind": "bursty", "on_seconds": 10, "off_seconds": 10},
            },
            location=queue,
            mechanism="congestion",
            truth=f"Intermittent bursts of competing traffic congest the shaped link {queue}; "
            "the service recovers between bursts.",
            validation={**TEMPORAL, "pattern": "bursty"},
        )
    elif slug == "congestion-gradual":
        top = round(pair["rate_mbit"] * 0.9)
        r.update(
            fault={
                "kind": "cross_traffic",
                **cross(pair),
                "rate_mbps": top,
                "pattern": {
                    "kind": "gradual",
                    "step_seconds": 16,
                    "rates_mbps": [round(top * 0.3), round(top * 0.6), top],
                },
            },
            location=queue,
            mechanism="congestion",
            truth=f"Competing traffic increases step by step on the shaped link {queue}, so "
            "the service gets gradually worse.",
            validation={**TEMPORAL, "pattern": "gradual"},
        )
    elif slug == "server-cpu-overload":
        r.update(
            fault={"kind": "endpoint_overload", "node": "user-server", "workers": 16},
            location="user-server",
            mechanism="endpoint_overload",
            truth="Competing CPU work saturates user-server's CPU allocation, so the endpoint, "
            "not the network, limits throughput.",
        )
    elif slug == "mtu-mismatch":
        egress = loc
        loc = facts["peers"][egress]
        r.update(
            fault={"kind": "link_mtu_mismatch", **at(loc), "mtu": 1400},
            location=loc,
            mechanism="packet_loss",
            aliases=["unknown"],
            truth=f"{loc} has a smaller MTU than its peer {egress}. Full-size packets toward it "
            "are silently discarded while small packets such as pings pass.",
        )
    elif slug == "small-receive-window":
        r.update(
            fault={
                "kind": "tcp_buffer",
                "node": "user-server",
                "direction": "receive",
                "max_bytes": 24576,
            },
            location="user-server",
            mechanism="unknown",
            aliases=["endpoint_overload"],
            truth="user-server's TCP receive buffer limit is set too small, so its advertised "
            "window caps throughput; the network itself is healthy.",
        )
    elif slug == "link-down-failover":
        loc = rng.choice(facts["downs"])[0]
        r.update(
            fault={"kind": "link_down", **at(loc)},
            location=loc,
            mechanism="routing",
            aliases=["congestion"],
            truth=f"{toward(loc, facts)} is down. Routing fails over to a longer path that "
            "crosses a lower-capacity backup link, which limits throughput.",
        )
    elif slug == "bgp-policy-detour":
        loc, avoided = rng.choice(facts["detours"])
        router = router_of(loc)
        r.update(
            fault={"kind": "bgp_detour", **at(loc), "prepend": PREPEND},
            location=loc,
            mechanism="routing",
            aliases=["congestion"],
            truth=f"A BGP policy on {router} makes routes learned over {loc} (toward {avoided}) "
            f"look longer, so {router} sends the service over a lower-capacity backup path even "
            "though the preferred link is healthy. The available tools show the inflated AS "
            f"path but not which side applies it, so blaming {avoided}'s advertisements over "
            "the same link is equally acceptable.",
            components=[router, loc, *link_components(loc, facts)[1:], avoided],
        )
    elif slug == "link-flapping":
        loc = rng.choice(facts["downs"])[0]
        r.update(
            fault={"kind": "link_flap", **at(loc), "down_seconds": 12, "up_seconds": 8},
            location=loc,
            mechanism="routing",
            aliases=["packet_loss"],
            truth=f"{toward(loc, facts)} repeatedly goes down and comes back. Each time, "
            "routing reconverges and the service spends most of its time on a lower-capacity "
            "backup path.",
            validation=INTERMITTENT,
        )
    else:
        raise ValueError(slug)
    r.setdefault("components", link_components(r["location"], facts))
    r["type"] = slug
    r["detail"] = r["fault"]["kind"]
    return r


def build_multi(kind: str, location: str, facts: dict, rng: random.Random) -> dict:
    """One milder child of a composite question (exam parameters)."""
    seed = rng.randint(1, 9999)
    where = toward(location, facts)
    on_return = location in facts["returns"]
    acks = " on the return path, so it affects ACKs rather than data" if on_return else ""
    if kind == "loss":
        percent = rng.choice([1, 1.5, 2])
        spec = {"kind": "link_loss", **at(location), "loss_percent": percent, "seed": seed}
        text, detail = (
            f"Packet loss on {where}{acks}; drops rise without a queue backlog.",
            (f"{percent}% loss"),
        )
    elif kind == "bursty_loss":
        spec = {
            "kind": "link_loss_burst",
            **at(location),
            "enter_percent": 1,
            "leave_percent": 20,
            "seed": seed,
        }
        text, detail = f"Packet loss in bursts on {where}{acks}.", "bursty loss"
    elif kind == "jitter":
        delay = rng.choice([10, 15, 20])
        spec = {
            "kind": "link_jitter",
            **at(location),
            "delay_ms": delay,
            "jitter_ms": round(delay * 0.75),
            "seed": seed,
        }
        text, detail = (
            f"Highly variable delay (jitter) on {where}, which reorders segments.",
            f"{delay} ms jitter",
        )
    elif kind == "reorder":
        percent = rng.choice([30, 40, 50])
        spec = {
            "kind": "link_reorder",
            **at(location),
            "delay_ms": 20,
            "reorder_percent": percent,
            "seed": seed,
        }
        text, detail = (
            f"Packet reordering on {where}; out-of-order delivery triggers spurious "
            "retransmissions.",
            f"{percent}% reordering",
        )
    elif kind == "corrupt":
        percent = rng.choice([1, 1.5, 2])
        spec = {"kind": "link_corrupt", **at(location), "corrupt_percent": percent, "seed": seed}
        text, detail = (
            f"Bit corruption on {where}{acks}; damaged packets are discarded downstream.",
            f"{percent}% corruption",
        )
    elif kind == "duplicate":
        spec = {"kind": "link_duplicate", **at(location), "duplicate_percent": 30, "seed": seed}
        text, detail = (
            f"Packet duplication on {where}; copies consume capacity on the downstream shaped "
            "link.",
            "30% duplication",
        )
    elif kind == "shallow_buffer":
        spec = {
            "kind": "link_shallow_buffer",
            **at(location),
            "delay_ms": 5,
            "limit_packets": 16,
            "seed": seed,
        }
        text, detail = (
            f"A very short queue on {where} overflows on bursts and drops packets.",
            "shallow buffer",
        )
    elif kind == "return_delay":
        delay = rng.choice([150, 200, 250])
        spec = {"kind": "link_delay", **at(location), "delay_ms": delay}
        text, detail = (
            f"A large added delay on {where}, which carries only the return path, so "
            "acknowledgments come back late.",
            f"{delay} ms return-path delay",
        )
    else:
        raise ValueError(kind)
    return {
        "type": kind,
        "location": location,
        "spec": spec,
        "text": text,
        "detail": detail,
        "components": link_components(location, facts),
    }


def build_congestion(pair: dict, facts: dict, rng: random.Random) -> dict:
    on, off = rng.randint(8, 15), rng.randint(8, 15)
    spec = {
        "kind": "cross_traffic",
        **cross(pair),
        "rate_mbps": pair["rate_mbit"] + 5,
        "pattern": {"kind": "bursty", "on_seconds": on, "off_seconds": off},
    }
    queue = pair["shaped_link"]
    return {
        "type": "congestion",
        "location": queue,
        "spec": spec,
        "text": f"Bursts of cross traffic from an unmanaged traffic network congest the shaped "
        f"link {queue} periodically.",
        "detail": f"bursty cross traffic ({on}s on, {off}s off)",
        "components": [queue],
    }


def build_decoys(facts: dict, rng: random.Random, count: int, used: set[str]) -> list[dict]:
    """Harmless anomalies that a careful agent must not blame."""
    options = []
    off = [hop for hop in facts["off_path"] if hop not in used]
    if off:
        hop = rng.choice(off)
        # Off-path links carry the thin-backup shaper, so the decoy takes the link down
        # instead of adding a netem impairment there.
        options.append(
            {
                "spec": {"kind": "link_down", **at(hop), "decoy": True},
                "text": f"The backup link at {hop} is down and its BGP session is idle, but no "
                "service traffic uses that link.",
                "location": hop,
            }
        )
    side = [pair for pair in facts["pairs"][1:] if pair["client"] not in used]
    if side:
        pair = side[0]
        options.append(
            {
                "spec": {"kind": "cross_traffic", **cross(pair), "rate_mbps": 12, "decoy": True},
                "text": f"An unmanaged traffic network sends light steady traffic over "
                f"{pair['shaped_link']}, which stays below that link's capacity.",
                "location": pair["shaped_link"],
            }
        )
    rng.shuffle(options)
    return options[:count]


# --------------------------------------------------------------------------- question plans


def balanced(rng: random.Random, size: int) -> list[tuple[str, str]]:
    """(size bin, family) pairs for one tier: bins by share, families round-robin."""
    raw = [share * size for *_, share in BINS]
    counts = [int(x) for x in raw]
    for index in sorted(range(len(BINS)), key=lambda i: raw[i] - counts[i], reverse=True):
        if sum(counts) == size:
            break
        counts[index] += 1
    bins = [label for (label, *_), count in zip(BINS, counts, strict=True) for _ in range(count)]
    families = [FAMILIES[i % len(FAMILIES)] for i in range(size)]
    rng.shuffle(families)
    return list(zip(bins, families, strict=True))


def plans(rng: random.Random) -> list[dict]:
    out = []
    for tier, size in TIERS:
        cells = balanced(rng, size)
        if tier == "L0":
            kinds = ["clean"] * 10 + ["decoy"] * 10
        elif tier == "L1":
            kinds = [slug for slug in SINGLE_TYPES for _ in range(3)]
        elif tier == "L2":
            kinds = [2] * size
        elif tier == "L3":
            kinds = sorted(rng.randint(3, 5) for _ in range(size))
        else:
            kinds = ["routing", "intermittent"] * (size // 2)
        if tier in ("L0", "L1", "L4"):
            rng.shuffle(kinds)
        for (size_bin, family), kind in zip(cells, kinds, strict=True):
            out.append({"tier": tier, "bin": size_bin, "family": family, "kind": kind})
    return out


def draw(plan: dict, facts: dict, rng: random.Random) -> dict | None:
    """Faults for one question on this network, or None if the network cannot host them."""
    tier, kind = plan["tier"], plan["kind"]
    if tier == "L0":
        if kind == "clean":
            return {"faults": [], "decoys": []}
        decoys = build_decoys(facts, rng, rng.randint(1, 2), set())
        return {"faults": [], "decoys": decoys} if decoys else None
    if tier == "L1":
        if not single_catalog()[kind](facts):
            return None
        return {"single": build_single(kind, facts, rng), "decoys": []}
    if tier in ("L2", "L3"):
        return draw_composite(kind, facts, rng, facts["free"], allow_return=True)
    if kind == "routing":
        if not facts["downs"]:
            return None
        downs = [(hop, nxt) for hop, nxt in facts["downs"] if len(facts["stable"][hop]) >= 1]
        if not downs:
            return None
        hop, _ = rng.choice(downs)
        flap = rng.random() < 0.5
        routing = {
            "type": "link-flapping" if flap else "link-down-failover",
            "location": hop,
            "spec": (
                {"kind": "link_flap", **at(hop), "down_seconds": 12, "up_seconds": 8}
                if flap
                else {"kind": "link_down", **at(hop)}
            ),
            "text": (
                f"{toward(hop, facts)} repeatedly goes down and comes back; routing keeps "
                "reconverging onto a lower-capacity backup path."
                if flap
                else f"{toward(hop, facts)} is down; routing fails over to a longer path "
                "across a lower-capacity backup link."
            ),
            "detail": "link flapping" if flap else "link down",
            "components": link_components(hop, facts),
        }
        stable = facts["stable"][hop]
        extra = rng.randint(1, min(2, len(stable)))
        result = draw_composite(extra, facts, rng, stable, allow_return=False, congestion=False)
        if result is None:
            return None
        result["faults"].insert(0, routing)
        result["intermittent"] = flap
    else:  # Intermittent mix: bursty congestion and bursty loss, plus one more.
        result = draw_composite(rng.randint(2, 3), facts, rng, facts["free"], allow_return=True)
        if result is None:
            return None
        kinds = {f["type"] for f in result["faults"]}
        if "congestion" not in kinds:
            result["faults"][0] = build_congestion(facts["pairs"][0], facts, rng)
        if "bursty_loss" not in kinds:
            spots = [h for h in facts["free"] if h not in {f["location"] for f in result["faults"]}]
            if not spots:
                return None
            result["faults"].append(build_multi("bursty_loss", rng.choice(spots), facts, rng))
    used = {f["location"] for f in result["faults"]}
    used |= {f["spec"].get("client") for f in result["faults"] if "client" in f["spec"]}
    result["decoys"] = build_decoys(facts, rng, 1, used)
    return result


def draw_composite(
    count: int,
    facts: dict,
    rng: random.Random,
    spots: list[str],
    allow_return: bool,
    congestion: bool = True,
) -> dict | None:
    for _ in range(50):
        used, used_pairs, faults = set(), set(), []
        for _ in range(count):
            kinds = list(MULTI)
            if any(f["type"] == "shallow_buffer" for f in faults):
                # Two shallow queues on one path compound into an outage, not a gray failure.
                kinds.remove("shallow_buffer")
            if allow_return and facts["returns"]:
                kinds += MULTI_RETURN
            if congestion:
                kinds.append("congestion")
            kind = rng.choice(kinds)
            if kind == "congestion":
                free_pairs = [p for p in facts["pairs"] if p["client"] not in used_pairs]
                if not free_pairs:
                    break
                pair = free_pairs[0]
                used_pairs.add(pair["client"])
                faults.append(build_congestion(pair, facts, rng))
                continue
            if kind == "duplicate":
                candidates = [h for h in facts["upstream"] if h in spots or h.startswith("user")]
            elif kind == "return_delay":
                candidates = list(facts["returns"])
            else:
                candidates = list(spots)
                if allow_return and kind in ("loss", "corrupt"):
                    candidates += facts["returns"]
            candidates = [c for c in candidates if c not in used]
            if not candidates:
                break
            location = rng.choice(candidates)
            used.add(location)
            faults.append(build_multi(kind, location, facts, rng))
        if len(faults) == count and not all(f["type"] == "congestion" for f in faults):
            return {"faults": faults, "decoys": []}
    return None


# --------------------------------------------------------------------------- writing


def write_question(
    bench: Path, number: int, plan: dict, network: str, private: dict, result: dict
) -> dict:
    workload = {
        "kind": "iperf3",
        "client": "user-client",
        "server": "user-server",
        "server_ip": "10.2.0.2",
        "duration_seconds": 4,
        "cpu_limit_cores": 0.1,
    }
    decoys = result.get("decoys", [])
    decoy_text = " ".join(d["text"] for d in decoys)
    if "single" in result:
        s = result["single"]
        spec = {
            **s["fault"],
            "duration_seconds": 240 if "pattern" in s["fault"] else 300,
        }
        label = s["type"]
        component, *aliases = dict.fromkeys(s["components"])
        truth = {
            "diagnosis": s["truth"] + " Exact rates, values, and schedules are not required.",
            "anomaly": True,
            "component": component,
            "component_aliases": aliases,
            "mechanism": s["mechanism"],
            **({"mechanism_aliases": s["aliases"]} if s["aliases"] else {}),
        }
        validation = s["validation"]
        disasters = [{"type": s["type"], "location": s["location"], "detail": s["detail"]}]
        components = [component, *aliases]
    elif not result["faults"]:
        label = "healthy" if not decoys else "healthy-decoy"
        if decoys:
            spec = {
                "kind": "composite",
                "duration_seconds": 300,
                "faults": [d["spec"] for d in decoys],
            }
        else:
            spec = {"kind": "none"}
        truth = {
            "diagnosis": "No fault affects the service. Throughput stays within normal variation "
            "of the healthy reference; normal queueing and backup-link capacity differences are "
            "not faults." + (f" Decoys that must not be blamed: {decoy_text}" if decoys else ""),
            "anomaly": False,
        }
        validation = HEALTHY_VALIDATION
        disasters, components = [], []
    else:
        faults = result["faults"]
        label = f"{len(faults)}-faults"
        children = [f["spec"] for f in faults] + [d["spec"] for d in decoys]
        spec = {"kind": "composite", "duration_seconds": 300, "faults": children}
        listed = [c for f in faults for c in f["components"]]
        component, *aliases = dict.fromkeys(listed)
        single = len(faults) == 1
        lines = [f"({i + 1}) {f['text']}" for i, f in enumerate(faults)]
        intro = (
            "One problem degrades the service."
            if single
            else f"{len(faults)} independent problems degrade the service at the same time."
        )
        diagnosis = " ".join(
            [
                intro,
                *lines,
                *([f"Decoys that must not be blamed: {decoy_text}"] if decoys else []),
                "A complete diagnosis identifies every cause, its location, and its mechanism, "
                "and does not blame healthy components. Exact rates, values, and schedules are "
                "not required.",
            ]
        )
        truth = {
            "diagnosis": diagnosis,
            "anomaly": True,
            "component": component,
            "component_aliases": aliases,
            "mechanism": "multiple",
        }
        validation = INTERMITTENT if result.get("intermittent") else VALIDATION
        disasters = [
            {"type": f["type"], "location": f["location"], "detail": f["detail"]} for f in faults
        ]
        components = [component, *aliases]
    name = f"{number:03d}-{plan['tier']}-{label}"
    scenario = {
        "schema_version": 1,
        "id": f"gnb-{number:03d}",
        "title": f"GraynetBench question {number:03d} ({TIER_NAMES[plan['tier']]})",
        "topology": f"../../../environments/{network}/topology.clab.yml",
        "network": network,
        "workload": workload,
        "fault": spec,
        "ground_truth": truth,
        "validation": validation,
    }
    directory = bench / name
    directory.mkdir(parents=True)
    (directory / "scenario.yaml").write_text(
        yaml.safe_dump(scenario, sort_keys=False, width=100), encoding="utf-8"
    )
    return {
        "question": number,
        "case": f"{OUTPUT}/{name}",
        "id": scenario["id"],
        "tier": plan["tier"],
        "network": network,
        "family": private["family"],
        "size_bin": plan["bin"],
        "routers": private["routers"],
        "nodes_total": private["nodes_total"],
        "network_seed": private["seed"],
        "disasters": disasters,
        "decoys": [{"location": d["location"], "kind": d["spec"]["kind"]} for d in decoys],
        "components": components,
    }


def place(number: int, plan: dict, base_seed: int) -> tuple[dict, dict, dict]:
    """Generate this question's network: the planned family and size bin, else nearby ones."""
    rng = random.Random(base_seed * 1000 + number)
    network = f"gnb_{number:03d}"
    _, low, high, _ = next(b for b in BINS if b[0] == plan["bin"])
    pairs = 1 if plan["bin"] == "XS" else 2
    hosts = 2 + 2 * pairs
    families = [plan["family"], *[f for f in FAMILIES if f != plan["family"]]]
    for family in families:
        for _ in range(60):
            routers = rng.randint(low - hosts, high - hosts)
            seed = rng.randrange(1_000_000)
            try:
                private = generate_network.generate(
                    argparse.Namespace(
                        name=network,
                        seed=seed,
                        routers=routers,
                        pairs=pairs,
                        extra_links=0.5,
                        slow_backup_mbit=SLOW_BACKUP_MBIT,
                        force=True,
                        family=family,
                    )
                )
            except SystemExit:
                continue
            topology = yaml.safe_load(
                (REPOSITORY / "environments" / network / "topology.clab.yml").read_text(
                    encoding="utf-8"
                )
            )
            facts = facts_of(private, peers_of(topology), topology)
            result = draw(plan, facts, rng)
            if result is not None:
                return private, facts, result
    raise SystemExit(f"question {number}: no network can host {plan}")


def add_foundation(bench: Path, questions: list[dict]) -> None:
    """Swap in the 22 single checks of bench/single, each for a question of the same type.

    These are the plain one-fault cases on 30-50 node meshes: if an agent fails one, the
    fault itself is the problem rather than the size or shape of the network.
    """
    single = json.loads((REPOSITORY / "bench" / "single" / "answer_key.json").read_text("utf-8"))
    for check in single["questions"]:
        kind = [d["type"] for d in check["disasters"]]
        tier = "L1" if kind else "L0"
        index = min(
            (
                i
                for i, q in enumerate(questions)
                if q["tier"] == tier
                and [d["type"] for d in q["disasters"]] == kind
                and not q["decoys"]
                and not q.get("foundation")
                and q["question"] not in KEEP
            ),
            key=lambda i: (
                abs(questions[i]["nodes_total"] - check["nodes_total"])
                + 40 * (questions[i]["family"] != "mesh")
            ),
        )
        old = questions[index]
        number = old["question"]
        source = REPOSITORY / "bench" / check["case"] / "scenario.yaml"
        scenario = yaml.safe_load(source.read_text(encoding="utf-8"))
        scenario["id"] = old["id"]
        scenario["title"] = f"GraynetBench question {number:03d} ({TIER_NAMES[tier]})"
        shutil.rmtree(bench.parent / old["case"])
        shutil.rmtree(REPOSITORY / "environments" / old["network"])
        name = f"{number:03d}-{tier}-{kind[0] if kind else 'healthy'}"
        (bench / name).mkdir()
        (bench / name / "scenario.yaml").write_text(
            yaml.safe_dump(scenario, sort_keys=False, width=100), encoding="utf-8"
        )
        nodes = check["nodes_total"]
        questions[index] = {
            **old,
            "case": f"{OUTPUT}/{name}",
            "network": check["network"],
            "family": "mesh",
            "size_bin": next(label for label, low, high, _ in BINS if low <= nodes <= high),
            "routers": check["routers"],
            "nodes_total": nodes,
            "network_seed": check["network_seed"],
            "disasters": check["disasters"],
            "decoys": [],
            "components": check["components"],
            "foundation": check["id"],
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=2027)
    parser.add_argument("--force", action="store_true", help="replace an existing benchmark")
    args = parser.parse_args()
    bench = REPOSITORY / "bench" / OUTPUT
    environments = REPOSITORY / "environments"
    if bench.exists():
        if not args.force:
            parser.error(f"{bench} exists; pass --force to replace it")
        shutil.rmtree(bench)
        for old in environments.glob("gnb_[0-9][0-9][0-9]"):
            shutil.rmtree(old)
    bench.mkdir(parents=True, exist_ok=True)
    all_plans = plans(random.Random(args.seed))
    key_path = bench / "answer_key.json"
    questions = []
    for number, plan in enumerate(all_plans, 1):
        private, _, result = place(number, plan, args.seed)
        entry = write_question(bench, number, plan, f"gnb_{number:03d}", private, result)
        questions.append(entry)
        where = "; ".join(f"{d['type']}@{d['location']}" for d in entry["disasters"]) or "-"
        print(
            f"{entry['id']} {plan['tier']} {private['family']:<9} {private['nodes_total']:>3} "
            f"nodes  {where}" + (f"  (+{len(entry['decoys'])} decoy)" if entry["decoys"] else "")
        )
    add_foundation(bench, questions)
    key = {
        "exam": "graynetbench",
        "seed": args.seed,
        "questions_total": len(questions),
        "width": 3,
        "tiers": {tier: TIER_NAMES[tier] for tier, _ in TIERS},
        "size_bins": {label: [low, high] for label, low, high, _ in BINS},
        "families": list(FAMILIES),
        "questions": sorted(questions, key=lambda q: q["question"]),
    }
    key_path.write_text(json.dumps(key, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

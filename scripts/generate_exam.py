"""Draw a seeded diagnosis exam of randomly composed gray-failure questions.

Each question picks a network tier, draws X disasters (1..5), and gives each a
random type and a random location on the service path. Types may repeat. The
questions are ordered like an exam: small network to real-large, and fewer to
more disasters within each tier. Every question is a composite fault, so each
disaster gets its own effect check during case validation.

Writes exams/exam_<letter>/qNN/scenario.yaml and a private answer_key.json.
Questions are split evenly across the four tiers (earlier tiers get any extra).

    python scripts/generate_exam.py --exam b --questions 50 --seed 3001
    python scripts/generate_exam.py --exam a --start 5 --only-tier small --count 5 --seed 9
"""

import argparse
import json
import random
import shutil
from pathlib import Path

import yaml

REPOSITORY = Path(__file__).resolve().parents[1]

# Small, mid, large, real-large. Two-path facts are fixed; generated meshes
# read their service path from the private generator.json.
TIERS = [
    ("small", "two_path"),
    ("mid", "mesh_n10"),
    ("large", "mesh_n20"),
    ("real-large", "large_mesh"),
]

MECHANISM = {
    "loss": ("packet_loss", []),
    "jitter": ("delay", []),
    "reorder": ("delay", ["packet_loss"]),
    "corrupt": ("packet_loss", []),
    "duplicate": ("unknown", ["congestion"]),
    "rate_limit": ("congestion", []),
    "congestion": ("congestion", []),
}
SINGLE_ONLY = {"rate_limit"}  # Hidden by other faults once the service is already slow.
RETURN_OK = {"loss", "corrupt"}  # Faults that also make sense on the ACK path.


def peers(topology_path: Path) -> dict[str, str]:
    topology = yaml.safe_load(topology_path.read_text(encoding="utf-8"))
    mapping = {}
    for link in topology["topology"]["links"]:
        a, b = link["endpoints"]
        mapping[a], mapping[b] = b, a
    return mapping


def tier_facts(network: str) -> dict:
    env = REPOSITORY / "environments" / network
    topology = env / "topology.clab.yml"
    if network == "two_path":
        return {
            "topology": topology,
            "forward": ["user-client:eth1", "r2:eth3"],
            "upstream": ["user-client:eth1"],  # Before the primary-link shaper.
            "return": ["r2:eth1", "user-server:eth1"],
            "pairs": [
                {
                    "client": "load-client",
                    "server": "load-server",
                    "server_ip": "10.4.0.2",
                    "queue": "r1:eth3",
                    "rate": 40,
                }
            ],
            "environment": "../../../environments/two_path/environment_exam.md",
            "peers": peers(topology),
        }
    private = json.loads((env / "generator.json").read_text(encoding="utf-8"))
    shaped = {pair["shaped_link"] for pair in private["traffic_pairs"]}
    forward = [hop for hop in private["forward_hops"] if hop not in shaped]
    queue_index = private["forward_hops"].index(private["traffic_pairs"][0]["shaped_link"])
    upstream = [hop for hop in private["forward_hops"][:queue_index] if hop not in shaped]
    forward_set = set(private["forward_hops"])
    return {
        "topology": topology,
        "forward": [*forward, "user-client:eth1"],
        "upstream": [*upstream, "user-client:eth1"],
        "return": [hop for hop in private["return_hops"] if hop not in forward_set],
        "pairs": [
            {
                "client": pair["client"],
                "server": pair["server"],
                "server_ip": pair["server_ip"],
                "queue": pair["shaped_link"],
                "rate": pair["rate_mbit"],
            }
            for pair in private["traffic_pairs"]
        ],
        "environment": None,
        "peers": peers(topology),
    }


def draw_question(rng: random.Random, facts: dict, count: int) -> list[dict]:
    """Draw `count` disasters with distinct locations; types may repeat."""
    used_links: set[str] = set()
    used_pairs: set[str] = set()
    disasters = []
    while len(disasters) < count:
        kinds = ["loss", "jitter", "reorder", "corrupt", "duplicate", "congestion"]
        if count == 1:
            kinds.append("rate_limit")
        kind = rng.choice(kinds)
        if kind == "congestion":
            free = [p for p in facts["pairs"] if p["client"] not in used_pairs]
            if not free:
                continue
            pair = rng.choice(free)
            used_pairs.add(pair["client"])
            disasters.append({"type": kind, "location": pair["queue"], "pair": pair})
            continue
        candidates = facts["upstream"] if kind == "duplicate" else list(facts["forward"])
        if kind in RETURN_OK:
            candidates = [*candidates, *facts["return"]]
        candidates = [c for c in candidates if c not in used_links]
        if not candidates:
            continue
        location = rng.choice(candidates)
        used_links.add(location)
        disasters.append({"type": kind, "location": location})
    if count > 1 and all(d["type"] == "congestion" for d in disasters):
        # Bursty-only questions leave the service healthy between bursts, so the
        # case cannot show repeatable degradation. Draw again.
        return draw_question(rng, facts, count)
    return disasters


def child_spec(rng: random.Random, disaster: dict, single: bool) -> dict:
    kind = disaster["type"]
    if kind == "congestion":
        pair = disaster["pair"]
        spec = {
            "kind": "cross_traffic",
            "client": pair["client"],
            "server": pair["server"],
            "server_ip": pair["server_ip"],
        }
        if single:
            # Sustained, but leaves the service a share of the link.
            spec["rate_mbps"] = round(pair["rate"] * 0.6)
            disaster["detail"] = f"sustained cross traffic at {spec['rate_mbps']} Mbps"
        else:
            # Bursty and above line rate, so every burst overflows the shaper even when
            # other faults have already slowed the service.
            on, off = rng.randint(8, 15), rng.randint(8, 15)
            spec["rate_mbps"] = pair["rate"] + 5
            spec["pattern"] = {"kind": "bursty", "on_seconds": on, "off_seconds": off}
            disaster["detail"] = (
                f"bursty cross traffic at {spec['rate_mbps']} Mbps ({on}s on, {off}s off)"
            )
        return spec
    node, interface = disaster["location"].split(":")
    spec = {"node": node, "interface": interface, "seed": rng.randint(1, 9999)}
    if kind == "loss":
        spec.update(kind="link_loss", loss_percent=2 if single else rng.choice([1, 1.5, 2]))
        disaster["detail"] = f"{spec['loss_percent']}% loss"
    elif kind == "jitter":
        delay = 30 if single else rng.choice([10, 15, 20])
        jitter = 25 if single else round(delay * 0.75)
        spec.update(kind="link_jitter", delay_ms=delay, jitter_ms=jitter)
        disaster["detail"] = f"{delay}±{jitter} ms jitter"
    elif kind == "reorder":
        percent = 50 if single else rng.choice([30, 40, 50])
        spec.update(kind="link_reorder", delay_ms=30 if single else 20, reorder_percent=percent)
        disaster["detail"] = f"{percent}% reordering, {spec['delay_ms']} ms displacement"
    elif kind == "corrupt":
        spec.update(kind="link_corrupt", corrupt_percent=3 if single else rng.choice([1, 1.5, 2]))
        disaster["detail"] = f"{spec['corrupt_percent']}% corruption"
    elif kind == "duplicate":
        spec.update(kind="link_duplicate", duplicate_percent=50 if single else 30)
        disaster["detail"] = f"{spec['duplicate_percent']}% duplication"
    elif kind == "rate_limit":
        spec.update(kind="link_rate_limit", rate_mbps=24)
        disaster["detail"] = "24 Mbps rate limit"
    return spec


def sentence(disaster: dict, facts: dict) -> str:
    location = disaster["location"]
    peer = facts["peers"].get(location, "")
    toward = f" toward {peer.split(':')[0]}" if peer else ""
    where = f"{location}{toward}"
    on_return = location in facts["return"]
    path = " on the return path, so it affects ACKs rather than data" if on_return else ""
    return {
        "loss": f"Packet loss on {where}{path}; drops rise without a queue backlog.",
        "jitter": f"Highly variable delay (jitter) on {where}, which reorders segments and inflates RTT variance.",
        "reorder": f"Packet reordering on {where}; out-of-order delivery triggers spurious retransmissions.",
        "corrupt": f"Bit corruption on {where}{path}; damaged packets are discarded downstream without counting as queue drops.",
        "duplicate": f"Packet duplication on {where}; redundant copies consume capacity on the downstream shaped link.",
        "rate_limit": f"A reduced forwarding rate on {where}; the service queues there and caps near that rate.",
        "congestion": f"Cross traffic from an unmanaged traffic network congests the shaped link {where}"
        + (" periodically (bursty)." if "bursty" in disaster.get("detail", "") else "."),
    }[disaster["type"]]


def question_name(number: int, width: int) -> str:
    return f"q{number:0{width}d}"


def write_case(
    exam: Path,
    number: int,
    width: int,
    tier: str,
    network: str,
    facts: dict,
    disasters: list[dict],
    rng,
) -> dict:
    single = len(disasters) == 1
    children = [child_spec(rng, d, single) for d in disasters]
    components = []
    for d in disasters:
        components.append(d["location"])
        peer = facts["peers"].get(d["location"])
        if peer and not peer.startswith("load-"):  # Unmanaged controllers are not answers.
            components.append(peer)
    component, *aliases = dict.fromkeys(components)
    if single:
        mechanism, mechanism_aliases = MECHANISM[disasters[0]["type"]]
    else:
        mechanism, mechanism_aliases = "multiple", []
    lines = [f"({i + 1}) {sentence(d, facts)}" for i, d in enumerate(disasters)]
    intro = (
        "One problem degrades the service."
        if single
        else f"{len(disasters)} independent problems degrade the service at the same time."
    )
    diagnosis = " ".join(
        [
            intro,
            *lines,
            "A complete diagnosis identifies every cause, its location, and its mechanism,",
            "and does not blame healthy components. Exact rates, values, and schedules are not required.",
        ]
    )
    letter = exam.name.removeprefix("exam_")
    name = question_name(number, width)
    scenario = {
        "schema_version": 1,
        "id": f"exam-{letter}-{name}",
        "title": f"Exam {letter.upper()} question {number}",
        "topology": f"../../../environments/{network}/topology.clab.yml",
        "network": network,
        **({"environment": facts["environment"]} if facts["environment"] else {}),
        "workload": {
            "kind": "iperf3",
            "client": "user-client",
            "server": "user-server",
            "server_ip": "10.2.0.2",
            "duration_seconds": 4,
            "cpu_limit_cores": 0.1,
        },
        "fault": {"kind": "composite", "duration_seconds": 300, "faults": children},
        "ground_truth": {
            "diagnosis": diagnosis,
            "anomaly": True,
            "component": component,
            "component_aliases": aliases,
            "mechanism": mechanism,
            **({"mechanism_aliases": mechanism_aliases} if mechanism_aliases else {}),
        },
        "validation": {
            "metric": "throughput_mbps",
            "effect": "degraded",
            "direction": "decrease",
            "threshold": 0.20,
            "min_samples": 5,
            "max_baseline_cv": 0.15,
            "recovery_tolerance": 0.15,
            "min_affected_fraction": 0.80,
        },
    }
    directory = exam / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "scenario.yaml").write_text(
        yaml.safe_dump(scenario, sort_keys=False, width=100), encoding="utf-8"
    )
    return {
        "question": number,
        "case": f"{exam.name}/{name}",
        "id": scenario["id"],
        "tier": tier,
        "network": network,
        "disasters": [
            {"type": d["type"], "location": d["location"], "detail": d.get("detail", "")}
            for d in disasters
        ],
        "components": [component, *aliases],
    }


def tier_sizes(questions: int) -> list[int]:
    """Split questions across the tiers as evenly as possible, earlier tiers first."""
    base, extra = divmod(questions, len(TIERS))
    return [base + (1 if index < extra else 0) for index in range(len(TIERS))]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exam", required=True, help="exam letter, written to exams/exam_<letter>")
    parser.add_argument("--questions", type=int, default=20)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--max-disasters", type=int, default=5)
    parser.add_argument("--start", type=int, help="question number to redraw in place")
    parser.add_argument("--only-tier", help="tier of the redrawn question")
    parser.add_argument("--count", type=int, help="number of disasters for a redraw")
    parser.add_argument("--force", action="store_true", help="replace an existing exam")
    args = parser.parse_args()
    if not args.exam.isalpha() or not args.exam.islower():
        parser.error("--exam must be a lowercase letter or word")
    rng = random.Random(args.seed)
    exam = REPOSITORY / "exams" / f"exam_{args.exam}"
    key_path = exam / "answer_key.json"
    if args.only_tier:
        if args.start is None:
            parser.error("a redraw needs --start")
        key = json.loads(key_path.read_text(encoding="utf-8"))
        width = key["width"]
        tier, network = next(t for t in TIERS if t[0] == args.only_tier)
        facts = tier_facts(network)
        count = args.count or rng.randint(1, args.max_disasters)
        disasters = draw_question(rng, facts, count)
        entry = write_case(exam, args.start, width, tier, network, facts, disasters, rng)
        key["questions"] = [q for q in key["questions"] if q["question"] != args.start] + [entry]
        key["questions"].sort(key=lambda q: q["question"])
        key.setdefault("redraws", []).append({"question": args.start, "seed": args.seed})
        key_path.write_text(json.dumps(key, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(entry))
        return 0
    if exam.exists():
        if not args.force:
            parser.error(f"{exam} exists; pass --force to replace it")
        shutil.rmtree(exam)
    width = max(2, len(str(args.questions)))
    questions = []
    seen: set[tuple] = set()
    number = 1
    for (tier, network), size in zip(TIERS, tier_sizes(args.questions), strict=True):
        facts = tier_facts(network)
        counts = sorted(rng.randint(1, args.max_disasters) for _ in range(size))
        for count in counts:
            for _ in range(200):
                disasters = draw_question(rng, facts, count)
                signature = (network, frozenset((d["type"], d["location"]) for d in disasters))
                if signature not in seen:  # Never ask the same question twice.
                    break
            else:
                raise SystemExit(f"could not draw a distinct {count}-disaster {tier} question")
            seen.add(signature)
            questions.append(write_case(exam, number, width, tier, network, facts, disasters, rng))
            number += 1
    key = {
        "exam": args.exam,
        "seed": args.seed,
        "questions_total": args.questions,
        "width": width,
        "questions": questions,
    }
    key_path.write_text(json.dumps(key, indent=2) + "\n", encoding="utf-8")
    for q in questions:
        print(
            f"{q['id']} {q['tier']:<10} {len(q['disasters'])}x: "
            + "; ".join(f"{d['type']}@{d['location']}" for d in q["disasters"])
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

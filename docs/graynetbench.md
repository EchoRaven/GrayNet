# GraynetBench single-fault checks

GraynetBench starts with a numbered list of single-fault checks, `001` to `022`.
Each check injects exactly one gray failure (or none, for the healthy control)
into its own randomly generated network of 30–50 nodes, and asks the agent to
find it with the standard prompt and read-only tools. A check is the
foundation for harder exams: it shows that each fault type is observable and
solvable on its own before faults are combined.

| # | Check | Fault | Validation |
|---|---|---|---|
| 001 | healthy-control | none | stable |
| 002 | packet-loss | random loss on a forward-path link | steady |
| 003 | return-path-delay | large delay on a link used only by the return path (asymmetric latency) | steady |
| 004 | bursty-loss | loss in bursts (Gilbert-Elliott) | steady |
| 005 | corruption | bit corruption, discarded at the receiver | steady |
| 006 | duplication | packet duplication at the client access link | steady |
| 007 | constant-delay | large constant added delay | steady |
| 008 | jitter | highly variable delay | steady |
| 009 | reordering | out-of-order delivery | steady |
| 010 | rate-limit | reduced forwarding rate with a queue | steady |
| 011 | ack-path-rate-limit | very low rate on the return path | steady |
| 012 | policer | token-bucket policer: drops above a rate, almost no queue | steady |
| 013 | shallow-buffer | very short queue that overflows on bursts | steady |
| 014 | congestion-sustained | steady competing traffic on a shaped link | steady |
| 015 | congestion-bursty | competing traffic in on/off bursts | temporal |
| 016 | congestion-gradual | competing traffic rising step by step | temporal |
| 017 | server-cpu-overload | competing CPU work on the server | steady |
| 018 | mtu-mismatch | one end of a link has a smaller MTU | steady |
| 019 | small-receive-window | server TCP receive buffer capped | steady |
| 020 | link-down-failover | link down, routing fails over to a thin backup link | steady |
| 021 | bgp-policy-detour | BGP AS-path prepend steers traffic onto a thin backup path | steady |
| 022 | link-flapping | link repeatedly goes down and up | intermittent |

Validation classes, checked on the live network before the agent runs:

- **steady**: at least 80% of 5 user transfers are at least 20% slower than the
  healthy baseline, the baseline varies by at most 15%, and throughput
  recovers after the fault is removed.
- **intermittent**: the fault comes and goes, so some transfers are untouched.
  12 transfers; the median is at least 20% slower and at least half are
  degraded. The fault always stays visible in interface counters or routing
  state, so a careful agent can find it even when a transfer looks healthy.
- **temporal**: 12 transfers that must show the injected time pattern (bursty
  or gradual).
- **stable** (healthy control): no repeatable change.

A check that fails validation is reported as invalid and is not scored; the
agent is never started for it. All 22 checks validated on their networks
(seed 41).

Two candidate faults were measured and left out because they are not gray
failures on these networks:

- **ACK-path loss**: TCP acknowledgments are cumulative, so random or bursty
  loss on the return path up to the injector's 50% cap barely slows transfers
  (median within 3% of healthy), and longer loss bursts break the transfer
  outright.
- **Small send buffer**: Linux always lets a sender queue one ~64 KB
  segmentation batch, so even a 4 KB `tcp_wmem` cap leaves a 10 ms,
  38 Mbit/s path at full speed.

## Files

- `bench/single/NNN-<slug>/scenario.yaml` – one case per check.
- `bench/single/answer_key.json` – private answer key (fault, location,
  network, node count). Never give it to the agent.
- `environments/bench_NNN/` – the random network for check `NNN`
  (Containerlab topology and FRR configuration).

The list is deterministic. To rebuild exactly the same networks and checks:

```sh
uv run python scripts/generate_bench.py --seed 41 --force
```

A different `--seed` gives a new random network for every check.

## Machine requirements

- Linux with cgroup v2, Docker, [Containerlab](https://containerlab.dev),
  `ethtool`, `nsenter` (util-linux) and iproute2. WSL 2 (Ubuntu 24.04) works.
- About 2 GB of free RAM for the largest (50-node) network (measured: about
  24 MiB per FRR router, about 1 MiB per host); 4 CPU cores or more.
- Python 3.11+ and [uv](https://docs.astral.sh/uv/).
- An agent login: a Codex `auth.json` (ChatGPT sign-in) or another supported
  driver. The judge uses the same Codex login.

The network, agent, tools, judge and results all run on this one machine.

## Set up

From the repository root:

```sh
uv sync --locked
sudo docker build -t graynet-host:0.1 docker/hosts
sudo docker build -t graynet-codex:0.1 -f docker/codex/Dockerfile .
sudo .venv/bin/python -m graynet audit-agent-isolation
```

Sign in to Codex as a normal user (on a machine without a browser, use the
device code flow) and note where `auth.json` is saved, usually
`~/.codex/auth.json`:

```sh
codex login --device-auth
```

## 1. Validate the checks (no agent, no model quota)

Each check takes about 2–4 minutes:

```sh
for case in bench/single/0*; do
  sudo .venv/bin/python -m graynet validate-case "$case" \
    --output "results/bench-validate/$(basename "$case")"
done
```

Each run prints `case valid` or `case invalid` with the baseline, incident and
recovery throughput.

## 2. Run an agent on the checks

```sh
sudo .venv/bin/python scripts/run_exam.py bench/single \
  --agent codex --model gpt-6-astra --reasoning-effort low \
  --auth-file /home/<user>/.codex/auth.json --judge-model gpt-6-astra \
  --timeout 900 --max-tool-calls 150 \
  --output bench/single/results_codex.csv
```

- `--questions 4,12,18` runs only some checks; `--first` / `--last` run a range.
- Checks run one at a time; each deploys its network, runs the agent, judges the
  answer and tears the network down. Plan for about 8–12 minutes per check.
- `--score-only` rescores existing runs without starting any network.

The CSV has one row per check: the ground truth, the agent's answer, and the
judge's verdict on detection, localization, mechanism and grounding. Full run
records are under `results/runs/<case-id>/`.

## Troubleshooting

- `refresh token was already used` or `401 Unauthorized`: the Codex login
  expired. Run `codex login --device-auth` again.
- `You've hit your usage limit`: the ChatGPT plan's 5-hour window is used up;
  rerun the remaining checks with `--questions` after the reset.
- Leftover containers after an interrupted run:
  `sudo containerlab destroy --topo environments/bench_NNN/topology.clab.yml --cleanup`.

# GraynetBench-200: running the full benchmark

GraynetBench-200 has 200 diagnosis questions, `gnb-001` to `gnb-200`. Every question
runs on its own randomly generated network. The agent gets the standard prompt and
read-only tools and must find every cause of a user-reported slowdown, or say
that the network is healthy.

| Tier | Questions | What it is | What it measures |
|---|---|---|---|
| L0 | 001–020 | healthy: 10 clean networks, 10 with harmless decoys | false alarms |
| L1 | 021–083 | one fault: 21 fault types × 3, each on a different network | per-type ability |
| L2 | 084–137 | two simultaneous faults | stopping after the first fault |
| L3 | 138–180 | three to five simultaneous faults | completeness under clutter |
| L4 | 181–200 | hardest: routing failover or flapping with other faults, or intermittent mixes, plus a decoy | the ceiling |

**Foundation checks.** 22 of the L0 and L1 questions are the plain single checks from
[graynetbench.md](graynetbench.md), unchanged: one healthy network and each of the 21
fault types once, on 30–47 node meshes. If an agent fails one of these, the fault type
itself is the problem, not the size or shape of the network. The answer key marks them
with `foundation`. To run only these 22:

```
--questions 5,22,24,27,31,33,34,35,36,37,38,41,45,46,51,52,54,58,64,67,70,72
```

**Networks.** Five topology families, balanced within each tier (L0 and L1 lean
toward mesh because of the foundation checks):

- random mesh (ISP-like, with long-haul express links)
- multi-pod leaf-spine (data center)
- dual-homed campus tree
- metro rings
- scale-free (hub-heavy)

Four size bins: XS 8–15, S 16–40, M 41–90 and L 91–200 nodes. The real range is 10–198
nodes. Each router runs FRR with eBGP. Links off the service path are thinner
backup links (10 Mbit/s), so a routing failover is a real slowdown.

**Faults.** The L1 types are the 21 single-fault checks in
[graynetbench.md](graynetbench.md). Multi-fault questions combine milder versions of
these:

- loss and bursty loss
- jitter and reordering
- corruption and duplication
- shallow buffers
- return-path delay
- bursty congestion
- link down and link flapping

Decoys are real but harmless anomalies, for example a backup link that is down while no
service traffic uses it (its BGP session shows as idle), or light traffic that stays under
a link's capacity. A correct answer must not blame them.

A validation sample of 10 questions passed without an agent. It covered all tiers and
families and ranged from 10 to 168 nodes. A separate 200-node network (194 routers,
21-hop path) also validated in under 5 minutes end to end.

Every question validates on the live network before the agent starts: the slowdown must
be repeatable, and every listed loss or congestion cause must show its effect. A question
that fails validation is reported as invalid and is not scored.

## Files

- `bench/graynetbench/NNN-<tier>-<label>/scenario.yaml`: one case per question.
- `bench/graynetbench/answer_key.json`: the private answer key, with faults, locations,
  decoys, family, size and node count. Never give it to the agent.
- `environments/gnb_NNN/`: the network for question NNN. Foundation checks use
  `environments/bench_NNN/` instead.

Everything is deterministic. To rebuild exactly the same 200 questions:

```sh
uv run python scripts/generate_graynetbench.py --seed 2027 --force
```

## Machine requirements

- Linux with cgroup v2, Docker, [Containerlab](https://containerlab.dev), `ethtool`,
  `nsenter` (util-linux) and iproute2. WSL 2 with Ubuntu 24.04 works.
- **16 GB of RAM or more.** A 200-node network uses about 6 GB measured, plus the agent
  container. 8 GB machines can only run the XS, S and M questions.
- 4 or more CPU cores, Python 3.11+, and [uv](https://docs.astral.sh/uv/).
- The agent's login, such as a Codex `auth.json` or an Anthropic API key. The judge uses
  a Codex login.

The network, agent, tools, judge and results all run on this one machine.

## Set up (once per machine)

```sh
git clone <repository> graynet && cd graynet && git checkout graynet-hard-cases
uv sync --locked
sudo docker build -t graynet-host:0.1 docker/hosts
sudo docker build -t graynet-codex:0.1 -f docker/codex/Dockerfile .
sudo .venv/bin/python -m graynet audit-agent-isolation
codex login --device-auth      # as a normal user; note the path of ~/.codex/auth.json
```

## Run one agent

```sh
sudo .venv/bin/python scripts/run_exam.py bench/graynetbench \
  --agent codex --model gpt-6-astra --reasoning-effort low \
  --auth-file /home/<user>/.codex/auth.json --judge-model gpt-6-astra \
  --timeout 900 --max-tool-calls 150 \
  --output bench/graynetbench/results_<agent>.csv
```

- `--agent` takes `codex`, `claude` or `ollama`, and `--model` picks the model.
  Keep `--timeout 900 --max-tool-calls 150` the same for every agent so the results
  can be compared.
- **Split the run across machines** with `--first` and `--last`. For example, machine 1
  runs `--first 1 --last 50`, machine 2 runs `--first 51 --last 100`, and so on. Give each
  part its own `--output` CSV.
- `--questions 7,19,140` reruns only those questions, for example after a quota limit.
- `--score-only` rescores existing runs without starting any network.

**Time and quota.** A question takes about 8–15 minutes end to end, including deploying
its network, the agent's investigation (up to 15 minutes), judging and teardown. The
200-node networks add about 2 minutes. One agent on one machine needs **about 30–45
hours** for all 200 questions, so split across machines to finish in a day. On a ChatGPT
Plus plan the 5-hour limit covers only about 6 questions. Use a Pro plan or API billing
for a full run.

## Results

Each CSV has one row per question with:

- the ground truth
- the agent's answer
- the judge's verdict on detection, localization, mechanism and grounding

Full run records, including the agent's trajectory, tool calls and the network evidence,
are under `results/runs/gnb-NNN/`. Send back the CSV and `results/runs/`.

## Troubleshooting

- `refresh token was already used` or `401 Unauthorized`: sign in again with
  `codex login --device-auth`.
- `You've hit your usage limit`: wait for the reset, then rerun those questions with
  `--questions`.
- Containers left over after an interrupted run:
  `sudo containerlab destroy --topo environments/gnb_NNN/topology.clab.yml --cleanup`.

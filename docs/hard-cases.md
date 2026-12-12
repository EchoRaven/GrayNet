# Hard cases, larger networks, and diagnosis exams

This guide covers the additions on the `graynet-hard-cases` branch: new gray-failure
types, faults that happen at the same time, generated networks up to 50 nodes, and
seeded exams of randomly composed questions. Results from the first runs are in
[`reports/`](../reports/README.md).

## New fault types

Each is a `netem` impairment on one managed interface's egress, with a bounded value.

| Kind | Fields | Effect |
| --- | --- | --- |
| `link_jitter` | `delay_ms`, `jitter_ms` | Variable delay that reorders segments |
| `link_reorder` | `delay_ms`, `reorder_percent` | Packets overtake each other |
| `link_corrupt` | `corrupt_percent` | Bit errors; damaged packets die downstream, not in a queue |
| `link_duplicate` | `duplicate_percent` | Redundant copies; only hurts upstream of a bottleneck |
| `link_rate_limit` | `rate_mbps` | A hidden capacity limit with its own queue |

All accept an optional `seed`. Settings that are noticeable on the two-path network
(from live runs): jitter 30±25 ms, reordering 50% / 30 ms, corruption 3%,
duplication 50% at `user-client:eth1`, rate limit 24 Mbps. Weaker settings, such as
reordering at 8 ms, do not measurably degrade the service and are rejected.

## Several faults at once (`composite`)

```yaml
fault:
  kind: composite
  duration_seconds: 300
  faults:
    - {kind: link_loss, node: r31, interface: eth1, loss_percent: 1.5}
    - {kind: link_jitter, node: r39, interface: eth2, delay_ms: 10, jitter_ms: 8}
    - kind: cross_traffic
      client: load-client2
      server: load-server2
      server_ip: 10.4.1.2
      rate_mbps: 65
      pattern: {kind: bursty, on_seconds: 10, off_seconds: 10}
    - {kind: cross_traffic, client: load-client3, server: load-server3,
       server_ip: 10.4.2.2, rate_mbps: 12, decoy: true}
```

- 1 to 8 children, started together, verified separately, and stopped in reverse order.
- Children cannot share an interface or a traffic pair; at most one endpoint overload.
- Cross traffic may be sustained or bursty (not gradual).
- **Every non-decoy child must show its effect during the incident measurement**, or
  the case is rejected: lossy links must drop packets, and cross traffic must cause at
  least 100 drops on its target shaper. This keeps the reference diagnosis fair.
- `decoy: true` marks a deliberately harmless child (for example, busy traffic that
  stays under capacity). Decoys are exempt from the effect check and must not be in
  the ground truth.
- Bursty cross traffic should run **above** the link's capacity (for example 65 Mbps
  on a 60 Mbps link); otherwise a service slowed by other faults may never congest it.
- A case made only of bursty congestion cannot show repeatable degradation; mix in at
  least one steady fault.

Use `mechanism: multiple` and list every affected interface in the ground truth.

## Networks

| Tier | Profile | Routers | Nodes | Service path |
| --- | --- | --- | --- | --- |
| small | `two_path` | 2 | 6 | 1 hop |
| mid | `mesh_n10` | 10 | 16 | 5 hops |
| large | `mesh_n20` | 20 | 26 | 9 hops |
| real-large | `large_mesh` | 40 | 50 | 18 hops, asymmetric return path |

The meshes come from `scripts/generate_network.py`: a seeded random geometric graph,
one BGP AS per router, eBGP on every link, and deterministic best paths (shortest AS
path, then lowest router ID). The generator predicts the forward and return paths, and
the backend verifies those routes on the live lab before measuring.

```sh
python scripts/generate_network.py --name large_mesh --seed 23 --routers 40 --pairs 4
python scripts/generate_network.py --name mesh_n20 --seed 6 --routers 20 --pairs 2
python scripts/generate_network.py --name mesh_n10 --seed 2 --routers 10 --pairs 2
```

Each profile has shaped links on the service path (one 40 Mbps queue and 60 Mbps side
links) with an unmanaged traffic pair per shaped link (`extra_background` in
`network.yaml`, each naming its target `queue`). `generator.json` is private case
authoring data (service path, shaped links); it is never part of the agent's input.

## Cases

- `cases/link_{jitter,reorder,corrupt,duplicate,rate_limit}`: one new fault on two-path.
- `cases/two_path_mix`: corruption + duplication + bursty congestion on two-path.
- `cases/mesh_*`: 40-router cases (control, four single faults, and four mixes:
  `multi_sick`, `decoy`, `asymmetric`, `storm`). `mesh_storm` and the single-fault mesh
  cases have not been run live yet and may need retuning.

## Exams

`exams/exam_a` (20 questions), `exam_b` (50) and `exam_c` (100) are seeded draws from
`scripts/generate_exam.py`. Each question draws 1 to 5 disasters; each disaster gets a
random type (types may repeat) and a random interface on the service or return path.
Questions run from the small network to real-large, and from fewer to more disasters
within each tier. Every question is a composite fault, so every disaster is checked.

`answer_key.json` in each exam is the private key. Do not give it, `scenario.yaml`, or
`generator.json` to an agent or a human test taker.

Take an exam (Linux, root, from the repository root):

```sh
sudo .venv/bin/python scripts/run_exam.py exams/exam_a \
  --auth-file /absolute/path/to/auth.json --judge-model gpt-6-astra
sudo .venv/bin/python scripts/run_exam.py exams/exam_b --first 1 --last 10 --auth-file ...
.venv/bin/python scripts/run_exam.py exams/exam_a --score-only
```

Scoring is 1 point per question the judge passes. Two cautions from the first run:

- **The judge is not consistent about completeness.** It passed a question where the
  agent found 2 of 5 disasters because the answer did not claim to exclude others, and
  failed another for one omission. Report a strict score as well, or tighten the rubric.
- **Budget.** Each question costs roughly 100k (small network) to 750k (50 nodes) input
  tokens, mostly cached. A ChatGPT plan's usage limit ended the first exam run at
  question 14; questions after the limit fail as agent errors and should be rerun.

Draw a new exam, or redraw one question in place:

```sh
python scripts/generate_exam.py --exam d --questions 40 --seed 4001
python scripts/generate_exam.py --exam a --start 5 --only-tier small --count 5 --seed 2028
```

## Local agents (Qwen through Ollama)

The `ollama` driver runs a local model as the agent, so it costs no API quota
(only the judge does). It is a plugin registered in `pyproject.toml`
(`graynet.drivers` entry point); core execution never imports it.

- GrayNet runs the tool loop itself. The model's only actions are the same network
  tools Codex gets, through the same broker (budget, observation IDs, trace), plus a
  `submit_diagnosis` tool with the same answer schema. It has no shell, files, or
  network, so it cannot read the repository, answer keys, or evaluator.
- It receives the same task prompt as Codex, plus one line asking it to finish with
  `submit_diagnosis`. A rejected submission (unknown label, missing evidence, or no
  network observation yet) is returned to the model to fix, up to three times.
- Long investigations are kept within the model's context by shortening the oldest
  tool outputs; each tool output shown to the model is capped at 8,000 characters.
  The full outputs are always kept in `tools.json` and given to the judge.
- `--reasoning-effort medium|high` turns on the model's thinking mode; the default is off.

Setup on the Linux host (an NVIDIA GPU with about 8 GB or more is enough for an 8B model):

```sh
sudo apt-get install -y zstd
curl -fsSL https://ollama.com/install.sh | sh      # serves on 127.0.0.1:11434
ollama pull qwen3:8b
sudo .venv/bin/python -m graynet run-case cases/link_corrupt --agent ollama \
  --model qwen3:8b --judge-model gpt-6-astra --auth-file /absolute/path/to/auth.json
sudo .venv/bin/python scripts/run_exam.py exams/exam_a --agent ollama --model qwen3:8b \
  --auth-file /absolute/path/to/auth.json --output exams/exam_a/results_qwen.csv
```

`GRAYNET_OLLAMA_URL` points the driver at another Ollama server, and
`GRAYNET_OLLAMA_MODEL` changes the default model.

## Running on Windows with WSL2

The live lab needs Linux. On Windows, use a WSL2 Ubuntu distribution with systemd, and
install Docker Engine inside it (not Docker Desktop's WSL integration: the backend uses
`nsenter` into container namespaces, which must share the host's PID namespace). Then
install Containerlab, `ethtool`, `iproute2` and `util-linux`, pull
`quay.io/frrouting/frr:10.4.1`, and build the two images from the main README. A
50-node lab uses about 2-3 GB of memory.

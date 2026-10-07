# GrayNet: Benchmarking LLM Agents on Network Degradation Diagnosis

GrayNet is a benchmark under development for diagnosing network performance degradation that does not cause an obvious outage. It runs real Codex investigations against a Containerlab/FRR network, validates incidents independently, and scores structured diagnoses.

The initial portfolio shares one two-path environment and operational view:

| Case | Injected mechanism | Independent checks |
| --- | --- | --- |
| `healthy_control` | None | Stable service performance |
| `primary_congestion` | Sustained cross traffic | Traffic delivery, queue buildup, throughput loss |
| `link_loss` | 2% loss on the server access link | Drop counters, throughput loss |
| `link_delay` | 200 ms added access-link delay | RTT increase, no unintended drops, throughput loss |
| `endpoint_overload` | Competing CPU work | CPU saturation, throughput loss |
| `bursty_congestion` | 10-second on/off cross traffic | Degraded on-windows, healthy off-windows, repeated cycles |
| `gradual_congestion` | Increasing cross-traffic rates | Coverage of rate levels and a worsening throughput trend |

All cases require a stable healthy baseline, intact routing/reachability, and
recovery. The shared topology/configs are under `environments/two_path/`.
They also share `environments/two_path/incident.md`, the operator's report of
observed symptoms. General investigation instructions are supplied by the driver,
not repeated in case files. A different report requires an explicit `incident:`
path in that case's manifest.
The environment uses a 1500-byte data-plane MTU, verified disabled packet
offloads, a fixed healthy propagation delay, and the same endpoint CPU quota and
single-CPU placement in every phase. The resolved placement is verified and
recorded. These choices are calibrated using independent case validation, not
selected from agent scores.

The runner keeps case validity, agent completion, and diagnosis correctness separate. Invalid or broken cases are excluded. Agent errors on otherwise valid cases remain in the evaluation denominator.

## Local checks

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run graynet check-case tests/fixtures/sustained_congestion
uv run pytest
```

`check-case` checks the manifest and file references only. The included sample is a format fixture, not a verified network scenario.

## Evaluate Codex on Linux

Requires Linux with cgroup v2, Docker, Containerlab, `ethtool`, `nsenter` (util-linux), iproute2,
Python 3.11+, PyYAML, Pydantic v2, and a Codex `auth.json`
from a CLI login (subscription or API-key authentication). From the repo root:

Use `uv sync --locked` on the Linux host, then `sudo .venv/bin/python -m graynet`
instead of system Python below. If the checkout is shared with macOS, give Linux
its own environment with `UV_PROJECT_ENVIRONMENT=/opt/graynet-runtime/venv uv sync --locked`
and use that environment's Python; do not reuse a macOS virtual environment.

```sh
sudo docker build -t graynet-host:0.1 cases/primary_congestion/hosts
sudo docker build -t graynet-codex:0.1 -f docker/codex/Dockerfile .
sudo .venv/bin/python -m graynet audit-agent-isolation
sudo .venv/bin/python -m graynet run-case cases/primary_congestion --agent codex --auth-file /absolute/path/to/auth.json
sudo .venv/bin/python -m graynet run-case cases/healthy_control --agent codex --auth-file /absolute/path/to/auth.json
```

Run these cases sequentially; they use the same lab name. The runner refuses
to reuse an existing lab. Optional arguments are `--model`, `--reasoning-effort`,
`--timeout`, `--max-tool-calls`, and `--output`. Defaults are resolved from the
CLI account's model catalog and recorded; unsupported explicit choices fail
before deployment. Use the same explicit model/effort for comparative runs.

Codex runs non-root in a separate read-only container. It receives only the
incident, public operational context, and network tools. There is no repository,
answer key, evaluator, injector, Docker socket, or host session history in its
workspace. An external Unix-socket tool broker checks diagnostic arguments.
The agent has no direct internet route; a restricted proxy permits model and
authentication traffic. Credentials are copied temporarily, never baked into
images or included in results.

Each agent attempt has one directory under `results/runs/<case-id>/<timestamp-command-id>/`.
Experiment batches use `results/experiments/<experiment>/`, with their trial
directories under `runs/` and batch metadata in `experiment.json` and `summary.json`.
Both retain unsuccessful attempts; run directories are never overwritten.

Inside an agent run:

```text
run.json                identity, lifecycle status, artifact paths and hashes
result.json             case validity, agent outcome, score, reference, and metadata
agent/
  trajectory.md         readable investigation, including tool outputs
  trajectory.json       validated ATIF v1.7, with linked calls and observations
  tools.json            timestamped broker observations and denied calls
  diagnosis.json        submitted answer, if present
  metadata.json         resolved model, isolation, timing, and tokens
  input/                incident.md, complete prompt.txt, environment, config, schema
  logs/                 raw Codex events, stderr, and proxy log
evaluator/evidence.json private measurements, checks, and source/runtime snapshots
```

`--output` (or `--run-dir`) now names a **new directory**, not a JSON file.
Existing directories are never overwritten. Preflight failures retain `run.json`
with the error/stage but no fabricated evaluation result. Development outputs are
kept outside `results/`: `diagnostics/validation/`, `diagnostics/smoke/`,
`diagnostics/audits/`, and `diagnostics/stress/`. Both trees are Git-ignored.
Isolation audits have `audit.json`, not a scored `result.json`.

```sh
graynet summarize results/runs/<case-id>/<run-id>
graynet summarize results/runs/<case-id>
graynet import-results /path/to/old-run.json
graynet convert-trajectories diagnostics/imported
graynet check-trajectory results/runs/<case-id>/<run-id>/agent/trajectory.json
```

Legacy imports are copies under `diagnostics/imported/<case-id>/`; originals remain
unchanged. Original bytes, scores, timestamps, and provenance are retained.
Directory summaries discover only finished `result.json` records, not raw logs,
audits, or archived originals. Overlapping selections are deduplicated. Explicit
legacy JSON files still work. Select comparable research runs; do not mix pilot
debugging attempts into a performance estimate. Models, efforts, drivers, budgets,
and answer-contract hashes are grouped separately. ATIF models are reused from
SREGym's standalone converter; `check-trajectory` uses Harbor's vendored validator.
Conversion archives previous custom views under `agent/legacy/pre-atif/`, preserves
scores/raw logs, and updates manifest hashes. `--refresh` can regenerate existing
ATIF from its sources; the previous ATIF/Markdown are also archived. A valid completed diagnosis
exits zero even if wrong; agent errors and invalid/broken cases exit nonzero.

`validate-case` runs without an agent. `smoke-case` remains a scripted contract
test, not the evaluation agent.

## Experiments and integrity

```sh
uv run graynet audit-case cases/link_loss
uv run graynet plan-experiment experiments/pilot.yaml
sudo .venv/bin/python -m graynet run-experiment experiments/pilot.yaml --output results/experiments/pilot --auth-file /absolute/path/to/auth.json
sudo .venv/bin/python -m graynet resume-experiment results/experiments/pilot --auth-file /absolute/path/to/auth.json
```

The YAML configuration lists cases, explicit model/effort/budget configurations,
repetitions, and seeds. The runner shuffles a predeclared serial matrix, retains
every attempt, and writes `experiment.json`, `runs/`, `logs/`, and `summary.json`.
Packet-loss seeds vary by repetition; the ordering seed controls trial order,
not deterministic Linux execution. It freezes scenario/runtime hashes and refuses
changed inputs, overwrites, or silent retries of unfinished trials. Resume only
executes pending trials. Failed cleanup stops dispatching further trials.

Every real tool observation has an ID. Codex must cite IDs from its actual
network observations; fabricated, duplicate, inventory-only, and failed-tool
references fail the answer contract. This checks provenance, **not** whether the
explanation follows logically from the observations. Explanations remain available
for manual review. Queue tools return counters without simulator configuration;
Linux/FRR interface views exclude emulator and management metadata, and route
and socket views exclude management traffic. Known private markers in returned
observations invalidate an episode. This guard is not an exhaustive shortcut
audit. CPU telemetry is collected out of band so endpoint contention cannot starve it.
`healthy_reference` returns five measured normal service observations under the same
workload, including loaded TCP RTT and idle ping RTT separately. Queueing and
some drops can occur in healthy saturating TCP runs. History is not a current
health oracle: a diagnosis still requires observations of the current network.

Summaries separate environment and answer-contract revisions, retain valid agent
errors in the denominator, and include per-case outcomes, failure categories,
observed tool/time statistics, and 95% Wilson intervals. Recorded artifact hashes
are checked before aggregation. The one-repetition pilot is an integration test;
research comparisons need a predeclared repeated matrix and manual failure review.
New runs also separate runtime code, tool definitions, actual network/agent image
IDs, host software versions and resolved endpoint resource configurations.
`experiments/repeated-check.yaml` exercises healthy/loss/endpoint cases twice,
with loss seeds 11 and 12. `experiments/comparison.yaml` is a larger two-model, five-repeat
study template; creating its plan does not launch model evaluations.

To test every permitted command view against an actual healthy and impaired
network without spending model tokens, run (on Linux, with Docker privileges):

```sh
sudo .venv/bin/python scripts/audit_network_tools.py cases/link_loss --output diagnostics/audits/diagnostic-views
sudo .venv/bin/python scripts/stress_workloads.py cases/endpoint_overload --samples 40 --output diagnostics/stress/endpoint-stress
python scripts/check_experiment_artifacts.py results/experiments/pilot
```

The workload stress check preserves healthy/recovery phases and original
thresholds while repeating incident measurements. It does not run an agent,
retry failures or contribute to model-performance estimates.

See [architecture](docs/architecture.md) and
[case details](cases/primary_congestion/README.md).

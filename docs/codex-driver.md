# Codex execution and evaluation

The agent is Codex CLI, not a custom reasoning loop or a scripted diagnosis.
The adapter follows the local SREGym driver/container design: a separate agent
process, private credentials, explicit instructions, JSONL trajectories,
resource limits, and external validation.

## Implementation

- `graynet/codex_driver.py`: account/model preflight, fresh configuration,
  container startup, runtime policy checks, deadline enforcement, structured
  submission, trajectory/token capture, and cleanup.
- `docker/codex/Dockerfile`: pinned Codex CLI 0.158.0 plus Python. It includes
  the transport/proxy but no evaluator, cases, or answer keys.
- `docker/codex/entrypoint.py`: prepares a temporary Codex home and runs the
  CLI. Model discovery uses official app-server `model/list`, without a model turn.
- `graynet/mcp_stdio.py`: public stdio-to-Unix-socket transport, without private
  evaluator imports or case-file reads.
- `graynet/tools.py`: evaluator-side MCP broker for public inventory, generic
  read-only commands, bounded throughput/TCP RTT probes, endpoint CPU telemetry,
  and a fixed five-flow normal reference. Both routers and all
  managed interfaces can be inspected. Denied attempts are traced and budgeted.
- `graynet/network.py`: topology-derived device roles, diagnostic permissions,
  addresses and private environment checks.
- `graynet/faults.py`: bounded private injectors and recorded traffic schedules.
- `graynet/integrity.py`: visibility/evidence checks and reproducibility fingerprints.
- `graynet/experiments.py`: frozen serial matrices, seeds, attempts, resume rules,
  and artifact-verified aggregates.
- `graynet/egress_proxy.py`: CONNECT-only provider HTTPS proxy. Other hosts,
  ports, and non-public resolved IPs are rejected. No TLS interception/browsing API.
- `graynet/isolation.py`: common shortcut checks against the actual sandbox
  and broker, without model requests or real credentials.
- `graynet/containerlab.py`: live lifecycle, repeated workload measurements,
  quarter-second queue samples during tests, and observation across diagnosis.
- `graynet/reporting.py`: aggregate admitted cases without dropping valid
  episodes whose agent failed.
- `graynet/artifacts.py`: exclusive versioned run directories, artifact hashes,
  preserved legacy imports, and result discovery without duplicate counting.
- `graynet/trajectory.py`: ATIF v1.7 and readable investigations derived from
  provider events and broker observations, without inventing missing reasoning.
- `graynet/atif/`: reference Pydantic models reused from SREGym's standalone
  converter, plus Harbor's validator. Provenance/licenses are included.

## Access boundary

The agent is non-root, has no capabilities, cannot gain privileges, and has a
read-only root filesystem. Scratch space and Codex state are tmpfs. Its only host
mounts are public files, a broker socket directory, and a temporary read-only
credential file. The original credential is not modified and no complete user's
Codex directory or session history is forwarded. Temporary copies are removed
after the container stops; they are not included in results.

The evaluated agent joins an internal-only Docker network, not the lab or host
network. A separate proxy connects that network to an outbound bridge and permits
only the selected provider's model/authentication hosts. Local shell, multi-agent,
web search, apps, plugins, hooks, and memories are disabled in the fresh config.
The external broker validates node/argument arrays before Docker execution. It
has no generic shell-string endpoint and exposes no evaluation/injection controls.

Commands include BGP/routes/interfaces, queues on any managed interface, socket
statistics, and bounded pings to known data-plane addresses. Throughput probes
and monitoring serialize so simultaneous test flows do not create degradation.
Background traffic is visible through network counters, not injector processes.
Normal-reference history does not expose private admission counts. A submission
must cite current observations too; historical healthy data alone is insufficient.
Interface, route, queue and socket views exclude simulator/management metadata.
CPU samples are collected out of band, and throughput probes wait for server
readiness without retrying failed workloads.

The audit tests private-file/Docker access, score writes, direct egress, unexpected
destinations, unmanaged nodes, shell escapes, and router mutations. These are
tested access boundaries, not a claim that Docker is immune to kernel vulnerabilities.

## Submission and scoring

The response contains `detected`, `component`, `mechanism`, `explanation`, and
`evidence`. Components cover all public managed devices/interfaces; mechanisms
are congestion, packet loss, delay, endpoint overload, routing, multiple, and
unknown. This shared vocabulary is not generated from the current answer key.
Healthy answers use null labels. A submission without observed network evidence
is an agent error.

The scorer compares labels with the private reference and predeclared equivalences.
The `evidence` field contains observation IDs from completed network tools.
The driver verifies those IDs against the evaluator-owned broker trace. It does
not use an LLM judge to establish whether the explanation is causally sufficient.
It returns no score/validator feedback to the agent. Explanation/evidence is saved
for inspection, not automatically graded for every causal claim. Wrong answers
remain failures even if execution exits zero. Expired faults or failed observers
prevent scoring. Agent errors on valid cases count as unsuccessful episodes.

## Artifacts

Each attempt owns one directory under `results/<case-id>/<timestamp-command-id>/`.
`run.json` records identity, requested options, lifecycle status, timestamps,
relative artifact paths, and SHA-256 hashes. `result.json` is a small evaluation
record with validity, answer, score, private reference, and agent metadata. Large
network evidence and tool traces are stored separately, not embedded again.

```text
run.json
result.json
agent/
  trajectory.md           human-readable messages, tool arguments/outputs, usage
  trajectory.json         validated ATIF v1.7 with raw-source locations in extra
  tools.json              broker observations/denials, timestamps and durations
  diagnosis.json          parsed submission, when present
  metadata.json           model, effort, image, isolation, timing, calls, tokens
  input/
    prompt.txt            exact full instructions
    environment.md        public operational context
    config.toml           isolated config, without credentials
    diagnosis.schema.json answer contract
  logs/
    events.jsonl          original CLI output, including partial failed runs
    stderr.txt            CLI/runtime diagnostics
    egress.jsonl          proxy denial records
evaluator/
  evidence.json           private measurements and reproducibility snapshots
```

`trajectory.json` is canonical ATIF v1.7, not a GrayNet-specific schema. It uses
`agent`, sequential `step_id`, `source` and `message`, `tool_calls`, linked
`observation.results`, and `final_metrics`. GrayNet-specific status, provenance,
timing and warnings are stored in `extra`. The reference models are reused from
SREGym; every document is validated before being saved. `trajectory.md` renders
the same ATIF document. `check-trajectory PATH` invokes the vendored Harbor
validator, including sequential IDs and tool-call reference checks.

SREGym's Codex adapter reads rollout/session JSONL. This adapter handles the
`codex exec --json` stream we already record; the formats are not interchangeable.
Exec events lack per-inference boundaries, so ATIF steps represent recorded
interactions, not necessarily individual model calls. Codex `llm_call_count`
and per-inference metrics remain unknown. Reported reasoning summaries are
retained without reconstructing hidden reasoning. Turn usage is kept in
aggregate metrics, with partial/unknown coverage explicit and no invented cost.

Tool initiation and completion form one linked ATIF action/observation. The raw
source lines are retained in `extra`. Tool timestamps come from matched broker
records; missing message timestamps stay unknown. If a timeout cuts off CLI
output, completed broker observations are retained, but their delivery to the
agent is marked unconfirmed. Broker-only calls have unknown relative position
to provider messages. Original CLI output, including malformed lines, remains
in `logs/events.jsonl`. Unknown item types are retained in root `extra` with
warnings rather than silently dropped.

Network evidence includes raw iperf output, timestamps, queue backlog samples,
route/BGP/ping checks, source/config snapshots and hashes, Git revision/dirty
state, image IDs/digests, and runtime versions. Generated results are Git-ignored.
The entire results directory is evaluator-owned and never mounted into the agent.

Preflight failures and interruptions retain a manifest with the stage/error.
They are not represented as evaluated cases. Agent errors after case admission
still produce `result.json` and stay in the evaluation denominator. A stale
`running` manifest after abrupt host termination is an unfinished attempt, not
a successful run. Audits have `audit.json` rather than `result.json`.

`import-results OLD.json` copies historical runs into `results/imported/`, keeps
the original JSON byte-for-byte under `original/`, and copies only allowlisted
agent artifacts. It does not change old scores, fill unknown metadata, or claim
a new execution. `run.json` distinguishes the import time from unknown original
run time and records the original file's hash. Originals remain at their old paths.
Early records without a saved reference keep it unknown, and aggregate reports
exclude those episodes as `missing_reference`; their original score is still retained.
`summarize` accepts result files, a run directory, or a directory of runs, and
deduplicates overlapping inputs (including legacy originals plus imported copies).

`convert-trajectories RUN_DIR_OR_TREE` upgrades recorded derived views to ATIF.
It checks existing manifest hashes first, archives old JSON/Markdown under
`agent/legacy/pre-atif/`, then records postprocessing provenance and refreshed
artifact hashes. Evaluation results, originals, inputs and raw logs stay unchanged.
This is postprocessing, not a new evaluation run. Already converted ATIF records
are validated and left unchanged. Active/unfinished runs are not rewritten.
With `--refresh`, existing ATIF is also regenerated from its recorded sources;
the previous ATIF and Markdown are archived in a hash-named `agent/legacy/atif-*`
directory. This supports converter updates without erasing a prior export.

Input-token totals already contain cache hits; cached input is a subset, not an
additional total. Missing usage stays unknown. Dollar cost is null because the
driver has no actual per-run subscription charge. Later estimates must state
their pricing assumptions explicitly.

## Running

The root README has build/run commands. Defaults are 300 seconds and 64 tool calls.
`--model` and `--reasoning-effort` are optional; the account's CLI catalog resolves
defaults, which are recorded. Explicit unsupported choices fail before deployment,
without silently switching models. Use identical model/effort choices for comparisons.

Timeouts remove the named agent container, preserve partial artifacts, and allow
the network runner to validate recovery and tear down. `run-case` exits zero for
a valid completed experiment, including a wrong diagnosis; aggregate reports
compute performance. Scripted `smoke-case` remains only a contract test and is
reported separately.

Aggregation also separates different time/tool budgets and answer-schema hashes.
It separates operational context/configs, runtime source, tool definitions,
actual network/agent images, host software and resolved endpoint resources too.
Records predating contract hashing have an unknown hash; select only comparable
records, rather than pooling debugging attempts with research episodes. Healthy
agent errors are reported separately from false alarms on completed investigations.
Partial token observations are not presented as complete aggregate usage.

## Implementation references

- [SREGym adapter](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/clients/codex/codex_agent.py), [driver](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/clients/codex/driver.py), and [container runner](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/sregym/service/container_runner.py).
- [Codex non-interactive execution](https://learn.chatgpt.com/docs/non-interactive-mode).
- [MCP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).
- [App-server model discovery](https://learn.chatgpt.com/docs/app-server).

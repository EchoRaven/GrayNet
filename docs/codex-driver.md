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
  read-only commands, and a bounded throughput probe. Both routers and all
  managed interfaces can be inspected. Denied attempts are traced and budgeted.
- `graynet/egress_proxy.py`: CONNECT-only provider HTTPS proxy. Other hosts,
  ports, and non-public resolved IPs are rejected. No TLS interception/browsing API.
- `graynet/isolation.py`: common shortcut checks against the actual sandbox
  and broker, without model requests or real credentials.
- `graynet/containerlab.py`: live lifecycle, repeated workload measurements,
  quarter-second queue samples during tests, and observation across diagnosis.
- `graynet/reporting.py`: aggregate admitted cases without dropping valid
  episodes whose agent failed.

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
It returns no score/validator feedback to the agent. Explanation/evidence is saved
for inspection, not automatically graded for every causal claim. Wrong answers
remain failures even if execution exits zero. Expired faults or failed observers
prevent scoring. Agent errors on valid cases count as unsuccessful episodes.

## Artifacts

The top-level JSON holds the run, reference diagnosis, private validity evidence,
agent metadata, and trace. An adjacent `*-agent/` directory contains:

```text
prompt.txt              exact instructions
config.toml             isolated config, without credentials
diagnosis.schema.json   answer contract
events.jsonl            Codex events, including partial failed runs
stderr.txt              CLI/runtime diagnostics
tools.json              observations and denied calls with timestamps/durations
diagnosis.json          parsed submission, when present
egress.jsonl            proxy denial records
metadata.json           model, effort, image, isolation, timing, calls, tokens
```

Network evidence includes raw iperf output, timestamps, queue backlog samples,
route/BGP/ping checks, source/config snapshots and hashes, Git revision/dirty
state, image IDs/digests, and runtime versions. Generated results are Git-ignored.
Never share the top-level private evaluator record with an agent during its run.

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
Records predating contract hashing have an unknown hash; select only comparable
records, rather than pooling debugging attempts with research episodes. Healthy
agent errors are reported separately from false alarms on completed investigations.
Partial token observations are not presented as complete aggregate usage.

## Implementation references

- [SREGym adapter](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/clients/codex/codex_agent.py), [driver](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/clients/codex/driver.py), and [container runner](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/sregym/service/container_runner.py).
- [Codex non-interactive execution](https://learn.chatgpt.com/docs/non-interactive-mode).
- [MCP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).
- [App-server model discovery](https://learn.chatgpt.com/docs/app-server).

# GrayNet foundation

GrayNet separates case validity from agent performance. A diagnosis is scored only if the network case worked as intended. It follows Terminal-Bench's separation of task and external verification, and SREGym's deploy/inject/recover plus independent-oracle lifecycle. A real Codex driver now uses these boundaries on the first network cases.

## Case layout and visibility

```text
case/
├── scenario.yaml        # host-private workload, fault, ground truth, and thresholds
├── topology.clab.yml    # optional case-specific topology; shared profiles live in environments/
└── environment.md       # public operational context
```

Cases with a named network profile use `environments/<profile>/incident.md` by
default. This is the operator's report of observed symptoms, not the general agent
instructions. A case-specific report requires an explicit `incident: incident.md`
(or another permitted relative path) in `scenario.yaml`. Standalone cases without
a profile use their own `incident.md`. Sources must remain inside the case directory
or repository `environments/`, including after symlink resolution. All seven current
cases use the same shared report, including the healthy control.

Cases also have an explicitly public `environment.md`: managed devices, links,
addresses, and service expectations, without the fault selection, injector
parameters, reference diagnosis, or evaluation status. The runner loads the
private manifest on the host. Codex receives only the incident report, operational view,
and network tools. `check-case` checks manifest structure and file references,
not live network behavior.

The fixture in `tests/fixtures/sustained_congestion` illustrates the format. It is not an admitted benchmark case: its topology is only a contract fixture, and it has no live fault implementation.

Live cases select a named profile under `environments/`. The profile defines
managed device roles, permitted addresses, expected BGP peers/routes, the shaped
interface, and background workload endpoints. Data-plane interfaces and lab/node
identities come from the case topology. The backend, tool permissions, throughput
probe, and public answer vocabulary use these definitions rather than fixed node
names or the private ground truth. Router bind mounts are checked and snapshotted.
The current backend supports Linux/FRR and bounded iperf3 workloads; a new router
platform still needs an explicit backend implementation.

Packet-level conditions are explicit: the backend sets and verifies the profile's
data-plane MTU and disables/verifies TSO, GSO, and GRO on the owned interfaces.
The two-path profile has a fixed healthy 10 ms propagation delay and 40 Mbps
shaper; all portfolio cases use the same service endpoint CPU quota and single-CPU
placement. Actual cpuset/quota settings are checked after deployment and retained.
`faults.py` provides bounded cross traffic, link loss/delay, and competing CPU
work, plus a clock-driven traffic scheduler. Raw injector configuration remains
evaluator-private. Agents receive queue counters and out-of-band CPU observations,
not simulator parameters, controller processes, or arbitrary file access.
Both Linux and FRR interface views are projected onto managed data-plane state;
queue configuration, namespace IDs, Containerlab aliases, management routes and
management sockets are not returned. Failed commands expose a generic error,
not Docker's private container names or paths. A recorded-observation audit flags
known simulator/private markers and excludes an exposed episode from scoring.
This is a regression guard, not a claim that all shortcuts have been eliminated.

## One run

```text
deploy → baseline samples → inject → incident samples → pre-agent check
                                      ↓ if case has a measured effect
                                  agent diagnosis
                                      ↓
                         recover → recovery samples → final case check
                                      ↓
                            score only if case is valid
```

The backend owns deployment, workload measurement, injection, recovery, and
teardown. It measures the same service workload in each phase. Recovery is
idempotent and retried after partial failures. A valid case with an agent error
is an unsuccessful evaluated episode, not an excluded case.

During diagnosis, a background observer repeats service measurements, samples
queue backlog while traffic is active, and checks routing sessions, preferred
routes, reachability, and fault state. Observer workloads and agent throughput
probes serialize so concurrent test flows do not cause their own slowdown.
Before each flow, the controller waits for the server's next test-generation
readiness record. The [iperf3 server lifecycle](https://github.com/esnet/iperf/blob/3.17.1/src/iperf_server_api.c)
closes and reopens listeners between tests; client completion is not server
readiness. This matters under endpoint contention. Readiness is read out of band,
bounded by a deadline and retained privately. Unexpected generations and timeouts
are errors; failed workloads are never silently retried.
Observations are periodic; they do not capture every possible transient event.
A changed fault state or failed observer prevents scoring.
A measured validity failure during the agent window invalidates the case while
still collecting recovery measurements. Probe/observer execution errors are
separate backend errors. Completed samples and private workload-server logs are
retained even when a later measurement fails.

Agents can read normal historical throughput, loaded TCP RTT, idle ping RTT and
queue observations through `healthy_reference`. These are projections of actual
healthy measurements, identical in shape across incident types; no injector,
admission decision or answer key is returned.
The public window always contains five flows, regardless of the private
admission sample count. Its duration and queue counters cover only those flows;
longer temporal validation histories cannot identify a case through tool metadata.
A normal TCP flow can fill the operational queue and increase RTT even without
an injected fault, so idle RTT
is not a loaded-latency target. Current throughput probes report the same TCP
timing type. History alone cannot satisfy the investigation/evidence contract.

The sustained validator requires repeated nonnegative measurements, a stable
healthy baseline, a threshold-crossing median change, an affected-sample fraction,
and recovery. Healthy controls require stability. Temporal cases use a separate
validator: each service sample is matched to actual injector intervals, with
transition-spanning samples excluded from state/trend evidence. Bursty cases need
multiple observed on/off cycles with degraded on-windows and healthy off-windows.
Gradual cases need enough samples at three or more rates and a worsening trend.
Missing coverage, aliases, overlapping intervals, and flat trends are rejected.

A gradual case records a preview admission epoch, then verifies recovery before
starting a fresh ramp for the scored investigation. This avoids presenting only
the plateau to the agent after admission consumed the ramp. Both epochs are kept
explicitly; this is not a silent fault restart. Agent throughput probes use the
same workload as the observer and also contribute timestamped validation samples.

The diagnosis scores detection, localization, and mechanism independently.
Codex chooses from a public vocabulary of managed devices/interfaces and fault
categories, with free-form explanation/evidence. The case privately declares
equivalent labels, such as both endpoints of a link. The vocabulary is shared
between cases, not derived from the answer key. Explanations are retained for
review, not automatically graded for causal completeness. Submitted evidence must
reference real observation IDs. This prevents fabricated citations but does not
establish semantic correctness. Static case audits check visibility and whether
the reference can be expressed using the public answer contract.

## Agent/evaluator boundary

The [primary-path congestion case](../cases/primary_congestion/README.md) implements a two-path FRR/host topology. It checks both BGP peers, preferred routes, ping reachability, cross-traffic delivery, repeated user-throughput loss, queue counters, and recovery.

`run-case --agent codex` starts Codex CLI in a disposable non-root container.
It has a read-only root filesystem/public mounts, drops all capabilities, and
cannot gain privileges. No checkout, evaluator code, Docker socket, or host
session state is mounted. A public MCP transport reaches a per-run Unix socket
and external tool broker. Generic node/interface diagnostics replace the smoke
agent's answer-steering tool names. The broker checks argument forms and exposes
no arbitrary shell, files, processes, router mutation, or injector endpoint.

The agent has a deadline and tool budget. Its internal-only Docker network
reaches model/authentication hosts through a restricted CONNECT proxy, not a
general internet route. Runtime inspection checks the container policy before
the prompt is sent. `audit-agent-isolation` tests common shortcuts against the
actual container and broker boundary.

Records contain timestamped workload/queue observations, raw iperf output,
image IDs/digests, runtime versions, source/config snapshots and hashes, and
Git revision/dirty state. Shared topology and nested runtime sources are included;
adjacent credentials and bytecode caches are not swept into snapshots. Agent artifacts contain the exact prompt/schema/config,
JSONL events, calls, submission, wall time, and tokens. Missing usage is unknown;
the driver does not invent a dollar cost for subscription usage.

Each attempt now owns one directory: `run.json` for identity/status and artifact
hashes, `result.json` for the evaluation summary, `agent/` for input/trajectory/logs,
and `evaluator/evidence.json` for network observations and reproducibility records.
Individual agent evaluations default to `results/runs/<case-id>/<run-id>/`;
experiment batches keep their trials under `results/experiments/<experiment>/runs/`.
Validation, smoke tests, and audits default to the separate Git-ignored
`diagnostics/` tree. Explicit output directories override these defaults.
The canonical `agent/trajectory.json` uses validated ATIF v1.7 reference models
from SREGym. Tool observations reference their calls; custom metadata stays in
`extra`. `trajectory.md` is a readable view of the same ATIF document.
Large evidence is not duplicated in the summary. Preflight errors retain a failed
attempt manifest without an evaluation result. Historical records can be imported
as preserved copies with explicit provenance; imports are not new executions.

`experiments.py` freezes a predeclared case/model/effort/budget/repetition matrix
and runs it serially. It records ordering and loss seeds, source hashes, every
attempt, and aggregate outcomes. Changed inputs cannot be resumed into the same
cohort; incomplete trials are not silently replaced. Summaries separate cohort
revisions and retain valid-case agent errors, with per-case results and binomial
intervals. A small pipeline pilot is not a research performance estimate.
Aggregation also separates actual network image IDs and resolved host/resource
settings, rather than relying on mutable image tags alone.

## Design references

- [Terminal-Bench 2 task format](https://docs.harborframework.com/core-concepts/tasks/overview) and [separate verifier](https://docs.harborframework.com/core-concepts/tasks/separate-verifier)
- [iproute2 netem behavior and limits](https://man7.org/linux/man-pages/man8/tc-netem.8.html)
- [SREGym's problem lifecycle](https://github.com/SREGym/SREGym/blob/045c1032f856f334a1caddc2a8892140be047384/sregym/conductor/problems/base.py) and [integration validator](https://github.com/SREGym/SREGym/blob/045c1032f856f334a1caddc2a8892140be047384/tests/integration/validate_problem.py)
- [SREGym Codex driver](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/clients/codex/driver.py), [adapter](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/clients/codex/codex_agent.py), and [container runner](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/sregym/service/container_runner.py)

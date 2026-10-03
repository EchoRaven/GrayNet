# GrayNet foundation

GrayNet separates case validity from agent performance. A diagnosis is scored only if the network case worked as intended. It follows Terminal-Bench's separation of task and external verification, and SREGym's deploy/inject/recover plus independent-oracle lifecycle. A real Codex driver now uses these boundaries on the first network cases.

## Case layout and visibility

```text
case/
├── scenario.yaml        # host-private workload, fault, ground truth, and thresholds
├── topology.clab.yml    # host-controlled network definition
└── prompt.md            # public incident report shown to the agent
```

Cases also have an explicitly public `environment.md`: managed devices, links,
addresses, and service expectations, without the fault selection, injector
parameters, reference diagnosis, or evaluation status. The runner loads the
private manifest on the host. Codex receives only the prompt, operational view,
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
Observations are periodic; they do not capture every possible transient event.
A changed fault state or failed observer prevents scoring.

The first validator handles *sustained* faults only. It requires repeated nonnegative measurements, a sufficiently stable healthy baseline, a threshold-crossing median change in the specified direction, a minimum fraction of affected incident samples, and recovery close to baseline. Healthy controls instead require that the metric stay within a tolerance. Bursty or gradual cases need explicit time-window and trend checks; they must not be admitted using this sustained-fault validator.

The diagnosis scores detection, localization, and mechanism independently.
Codex chooses from a public vocabulary of managed devices/interfaces and fault
categories, with free-form explanation/evidence. The case privately declares
equivalent labels, such as both endpoints of a link. The vocabulary is shared
between cases, not derived from the answer key. Explanations are retained for
review, not automatically graded for causal completeness.

## Agent/evaluator boundary

The [primary-path congestion case](../cases/primary_congestion/README.md) implements a two-path FRR/host topology. It checks both BGP peers, preferred routes, ping reachability, cross-traffic delivery, repeated user-throughput loss, queue counters, and recovery. Three fresh runs passed on the initial Linux VM; see [pilot results](pilot-results.md).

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
Git revision/dirty state. Agent artifacts contain the exact prompt/schema/config,
JSONL events, calls, submission, wall time, and tokens. Missing usage is unknown;
the driver does not invent a dollar cost for subscription usage. See
[the driver note](codex-driver.md).

Each attempt now owns one directory: `run.json` for identity/status and artifact
hashes, `result.json` for the evaluation summary, `agent/` for input/trajectory/logs,
and `evaluator/evidence.json` for network observations and reproducibility records.
The canonical `agent/trajectory.json` uses validated ATIF v1.7 reference models
from SREGym. Tool observations reference their calls; custom metadata stays in
`extra`. `trajectory.md` is a readable view of the same ATIF document.
Large evidence is not duplicated in the summary. Preflight errors retain a failed
attempt manifest without an evaluation result. Historical records can be imported
as preserved copies with explicit provenance; imports are not new executions.

## Design references

- [Terminal-Bench 2 task format](https://docs.harborframework.com/core-concepts/tasks/overview) and [separate verifier](https://docs.harborframework.com/core-concepts/tasks/separate-verifier)
- [SREGym's problem lifecycle](https://github.com/SREGym/SREGym/blob/045c1032f856f334a1caddc2a8892140be047384/sregym/conductor/problems/base.py) and [integration validator](https://github.com/SREGym/SREGym/blob/045c1032f856f334a1caddc2a8892140be047384/tests/integration/validate_problem.py)
- [SREGym Codex driver](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/clients/codex/driver.py), [adapter](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/clients/codex/codex_agent.py), and [container runner](https://github.com/SREGym/SREGym/blob/1a668ee5aab5c5622ae748fe92c51d9f80458021/sregym/service/container_runner.py)

# First live case: validation results

On September 29, 2026, the `primary-congestion-01` case passed three fresh deploy → baseline → incident → recovery → teardown runs on an arm64 Ubuntu 24.04 OrbStack VM. The environment used Containerlab 0.79.0, Docker 29.1.3, FRR 10.4.1, and an Alpine 3.20 host image with iperf3 3.17.1.

Each phase contains five four-second user-throughput measurements. The table shows median throughput in Mbps:

| Run | Baseline | Incident | Recovery | Drop | Case result |
| --- | ---: | ---: | ---: | ---: | --- |
| 1 | 39.72 | 5.11 | 39.73 | 87.1% | valid |
| 2 | 39.75 | 5.10 | 39.70 | 87.2% | valid |
| 3 | 39.72 | 5.10 | 39.75 | 87.2% | valid |

In run 3, the competing flow sent 36.28 Mbps from `load-client`, and 35.18 Mbps arrived at `load-server` during the incident measurement window. The preferred-link shaper recorded 260,562 additional overlimits and 2,305 drops. All three incident checks found both BGP sessions established on both routers, the user and competing flows routed over the preferred link, and basic ping reachability intact. The lab containers were removed after each run.

These results establish that this case creates a repeatable degradation and recovers on this test host. They do not establish portability to every Linux host or claim fidelity to hardware switch queues. No LLM agent was evaluated in these runs. The raw evidence is in `results/primary-congestion-pilot-{1,2,3}.json` in this workspace; `results/` is intentionally Git-ignored because run files are generated artifacts.

A fourth fresh run used `smoke-case`. The case was valid (39.72 → 5.11 → 39.73 Mbps), and the scripted smoke agent made five allowed diagnostic calls before submitting a correct detection, component, and mechanism label. Its trace is in `results/primary-congestion-smoke-1.json`. This is a pipeline check, not a model-performance result.

## Real Codex runs (September 30)

The isolated CLI account catalog selected `gpt-6-astra`; runs below used low
reasoning effort. Codex used generic network tools and received no answer key or
injector controls. These are individual integration runs, not an estimate of
model performance across a benchmark.

| Run | Baseline / incident / recovery (Mbps) | Agent outcome | Tools | Agent wall time |
| --- | --- | --- | ---: | ---: |
| primary-congestion-codex-3 | 39.73 / 5.11 / 39.74 | Correct detection, localization, mechanism | 19 | 44.1 s |
| healthy-control-codex-2 | 39.73 / 39.73 / 39.73 | Correctly reported no degradation | 15 | 46.6 s |
| healthy-control-codex-timeout-1 | 39.75 / 39.71 / 39.72 | Enforced 5-second timeout; agent error, no score | See raw trace | See metadata |

The congestion run localized `r1:eth3` and identified congestion. It cited two
approximately 5.7 Mbps probes, the active route, increasing queue drops, a
528,177-byte queue backlog, and background ingress near 36 Mbps sharing a
40 Mbps egress link. Six observer workload records and repeated network checks
confirmed case validity during diagnosis. The healthy run distinguished normal
shaping/queueing from service degradation and did not report a fault.

Congestion usage was 80,848 input tokens (57,472 cached) and 825 output tokens.
Healthy-control usage was 82,551 input tokens (58,880 cached) and 713 output
tokens. Input totals include cache hits. Dollar cost is not inferred from
subscription usage. Raw records and adjacent `*-agent/` directories retain the
exact prompts/schemas/configs, events, observations, diagnoses, and private
case evidence.

The real isolation audits (`results/agent-isolation-audit-{1,2}.json`) passed all
17 checks: private-file/repository/Docker access, public-workspace writes,
direct egress, unexpected proxy destinations, unmanaged nodes, shell escape
attempts, and router mutations were blocked. Provider HTTPS remained reachable.
Runtime inspection also recorded the non-root, read-only, capability-dropped
agent policy in the scored runs. The deliberate timeout removed the agent and
allowed independent recovery validation. Agent timeouts on valid cases remain
in the overall success denominator; false-alarm rate is reported only for
completed healthy investigations, with healthy agent errors shown separately.

Earlier integration attempts are retained, not rewritten:

- `primary-congestion-codex-1`: unsupported `gpt-6.1-sol` CLI request; case valid,
  agent error. Model-catalog preflight was then added so this fails before deployment.
- `primary-congestion-codex-2`: correct free-form description of congestion at
  `r1:eth3`, but the original exact-label scorer rejected its longer labels.
  The raw score remains unchanged. A shared public answer vocabulary was defined
  before rerunning; the successful run above uses that contract.
- `healthy-control-codex-1`: incorrect FRR bind-mount target; backend failed before
  agent execution. This run is excluded. Mount-target validation and a regression
  test were added before the corrected control was run.

Runs made with different answer contracts or debugging budgets should not be
pooled into a research performance estimate. `summarize` is bookkeeping for the
selected input files; it is not a replacement for an experiment-selection policy.

## Storage update

The historical files above remain unchanged at their original paths. Preserved
copies are also available under `results/imported/<case-id>/<old-name>-<hash>/`,
with a readable `agent/trajectory.md`, separate evaluator evidence, and import
provenance. This is a storage conversion, not a new experiment. New attempts use
one run directory; see [the current artifact layout](codex-driver.md#artifacts).

Recorded agent trajectories have also been converted to ATIF v1.7. The old
custom trajectory JSON and Markdown are archived in each run's
`agent/legacy/pre-atif/`. Raw logs, diagnosis scores and recorded usage are
unchanged; only derived views and manifest artifact hashes were updated.

## Committed artifact-pipeline check

Fresh Codex episodes exercised commit `61cdaa2` on the same Linux VM, using
locked Python dependencies, `gpt-6-astra` / low, a 180-second deadline, and
40 tool calls. Congestion was valid at 39.73 / 5.10 / 39.72 Mbps and Codex
correctly detected, localized, and classified it (23 calls, 73.7 seconds).
The matched healthy episode was valid at 39.74 / 39.73 / 39.75 Mbps and Codex
correctly reported no degradation. Both native ATIF exports validated and both
run manifests matched every artifact hash. These remain integration checks,
not an estimate of benchmark performance. Records are under
`results/checkpoints/61cdaa2-{congestion,healthy}/`.

## Portfolio construction and shortcut regression (October 3)

The current portfolio shares one two-path environment: 1,500-byte MTU,
disabled/verified TSO/GSO/GRO, a fixed 10 ms healthy propagation delay,
a 40 Mbps bottleneck and the same endpoint CPU allocation in every case.
Admission debugging exposed two important issues:

- A 2% loss rule initially caused little throughput degradation because the
  emulated path had almost no RTT and then still used jumbo packets. These
  attempts were rejected. After configuring and checking packet size,
  offloads and healthy RTT, a fresh case measured 38.11 / 8.88 / 37.93 Mbps.
  The degradation threshold was not lowered to make the case pass.
- Endpoint contention initially starved an in-container telemetry command.
  CPU observations were moved out of band. A fresh 32-worker case measured
  37.95 / 6.43 / 37.98 Mbps, with independently observed allocation saturation.

Bursty and gradual cases also passed their time-window-aware admission checks.
Bursty windows showed about 4.88 Mbps while active and 38.07 Mbps while inactive.
The gradual case showed median throughput of 28.47, 18.91 and 4.58 Mbps at
10, 20 and 35 Mbps of competing traffic. Transition-spanning measurements were
excluded from state/trend evidence, rather than averaged into the conclusion.
These are validation examples on this VM, not portability or agent-performance claims.

The first seven-case Codex batch (`results/experiments/portfolio-integration-1/`)
passed service-impact checks and produced correct labels, but trace review found
an injector shortcut: Linux interface JSON exposed `qdisc: netem`, and the delay
diagnosis explicitly used it. Treat the batch as debugging evidence, not a clean
benchmark result. Original scores and trajectories are retained, not rewritten.

All interface views now hide simulator metadata, including the alternate FRR
view. Management routes/sockets and privileged runtime errors are filtered too.
A recorded-observation guard excludes episodes that expose known private markers.
The actual healthy/impaired diagnostic regression passed 104/104 command views
(`results/audits/diagnostic-views-1/`); a fresh sandbox audit passed 17/17 checks
(`results/audits/hardened-portfolio-isolation/`). These checks are deliberately
scoped: they do not establish that every possible benchmark shortcut is absent.

The hardened seven-case batch at `cade0c8`
(`results/experiments/portfolio-integration-2/`) finished with six valid episodes
and one excluded endpoint episode. All six valid diagnoses were correct and all
seven ATIF exports validated. The endpoint fault saturated CPU, but its impact
was not consistent enough during diagnosis; it was excluded with no score.
Keep this failed attempt in the record rather than replacing it with a successful
rerun. Labels alone would have hidden the case-validity problem.

Endpoint calibration then fixed CPU placement across every portfolio case.
Single-CPU attempts with 64 and 32 competing workers caused workload-control
resets and were rejected (`endpoint-affinity-{1,2}`). With 16 workers and explicit
workload-server logging, two fresh validation runs passed: 37.90 / 6.84 / 37.72
Mbps and 37.94 / 6.61 / 37.92 Mbps (`endpoint-affinity-{3,4}`). The threshold and
affected-sample requirement were unchanged. These admission runs are not agent
evaluations; further end-to-end checks use a new frozen revision.

The first revised endpoint Codex run (`endpoint-final-codex-1`) was valid during
diagnosis but the agent misclassified secondary queue drops as an independent
fault. Its incorrect component/mechanism labels remain unchanged. The next
seven-case batch (`portfolio-integration-3`, `d6a0fd8`) admitted every case and
produced five correct diagnoses; the endpoint was valid and correctly diagnosed.

Trace review then found an observation-contract confound in the healthy control:
the context described approximately 10 ms RTT without specifying that it was idle
RTT. The standard healthy TCP workload itself fills the operational queue;
baseline TCP mean RTT was approximately 101--114 ms in that episode. Codex
flagged loaded latency as degradation despite meeting the throughput expectation.
The recorded false-alarm score is retained, but it is not clean evidence of an
agent failure under an unambiguous latency expectation.

The context now distinguishes idle and loaded measurements. A new
`healthy_reference` tool returns actual normal observations under the same
workload, without fault selection or oracle status. Current probes report loaded
TCP RTT too. The answer contract still requires current observations: the agent
cannot submit based only on a known-healthy historical reference. Further runs
use a new cohort; the earlier batch is not rescored after this clarification.

The first reference-enabled batch (`portfolio-integration-4`, `d7c60de`) finished
all seven attempts, with six valid/correct diagnoses and one excluded endpoint
attempt. All seven ATIF files and visibility audits checked out. The healthy
episode correctly compared loaded TCP RTT with loaded historical RTT. Endpoint
contention still exposed an occasional workload control reset; its correct
diagnosis was not scored. The retained log showed the preceding flow ending and
the next server-listening generation being recorded. This suggested a race
between client completion and server readiness, rather than establishing it
conclusively. A new controller check waits for the expected next server generation
before starting each workload. Subsequent checks must test this change; the
excluded attempt remains unchanged.

The readiness stress run (`endpoint-readiness-stress-1`, `5c5448b`) completed all
40 incident probes, with 95% crossing the original degradation threshold and
37.88 / 6.47 / 37.95 Mbps phase medians. All 50 baseline/incident/recovery server
generations matched; one readiness check needed an additional 269 ms. The final
seven-case regression (`portfolio-integration-5`) admitted every case and all
diagnoses were correct. This checks integration, not general model performance.
All native ATIF, visibility audits and artifact hashes validated.

Final integrity review found another potential shortcut: the public normal
reference returned five flows for sustained cases but twelve for temporal cases,
following the private admission budget. There is no evidence here that agents
used this count, but it should not be available as a case-type hint. The reference
now always projects five real healthy flows, with duration and queue counters
computed only over that window. Original scores and traces stay unchanged;
reference-normalized runs use a new cohort.

## Final implementation checks (October 3)

Commit `c150582` passed 212 tests on macOS and Linux. The normalized reference was
also checked against actual saved baselines from every portfolio case: all seven
returned five observations with approximately 24-second reference windows,
including cases whose private admission used twelve samples. This was a read-only
projection check, not a re-execution or rescore of historical episodes.

The frozen `repeated-integration-1` experiment then ran six fresh Codex episodes
on that revision, using `gpt-6-astra` / low, 180 seconds and 40 tool calls:

| Case | Planned attempts | Valid episodes | Correct diagnoses |
| --- | ---: | ---: | ---: |
| Healthy control | 2 | 2 | 2 (no false alarms) |
| Link loss | 2 | 2 | 2 |
| Endpoint contention | 2 | 2 | 2 |

The recorded loss seeds were 11 and 12, matching the frozen plan. Both endpoint
episodes maintained degradation during diagnosis and recovered afterward; their
incident medians were 7.92 and 5.35 Mbps against approximately 37.9 Mbps healthy
baselines. There were no excluded cases or agent errors. All six native ATIF
exports, visibility audits, run artifact hashes and aggregate counts verified.
All seven exports in the earlier portfolio regression verified independently too.

Fresh runtime audits at `c150582` passed 17/17 sandbox checks
(`results/audits/final-isolation/`) and 104/104 healthy/impaired diagnostic views
(`results/audits/final-diagnostic-views/`). These remain bounded regression checks,
not proof that all possible shortcuts are absent.

The two experiment cohorts are retained separately: the seven-case regression
preceded public-history normalization, while the six repeated trials used the
normalized reference. Do not pool them into a paper performance estimate. The
70-trial two-model comparison template validates but has not been executed.
Broader case/topology coverage and a predeclared research study remain next steps.

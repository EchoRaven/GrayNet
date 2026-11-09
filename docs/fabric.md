# Multi-rack HTTP fabric

A network operator receives a report of slow or timed-out API requests.
The operator uses the public tools to decide whether service is degraded,
identify affected traffic, and locate and explain the cause.
The same report can lead to a healthy result. The task is read-only diagnosis.

## Network and workload

The fabric has four rack routers and two spines. Each rack router connects
to both spines. FRR runs BGP on these links. Equal-cost multipath routing
lets a rack router choose either spine for each TCP connection.

Four clients in two racks send requests to two API replicas and two separate
catalog replicas in the other racks. Each request uses a new TCP connection and
has a request ID. Each window contains 128 requests. The catalog workload
also gives the operator a comparison when only the API is affected.

The evaluator captures the first TCP packet and its reply at the routers.
It matches those packets to the client and server addresses and ports for each
request. This verifies the observed forward and return paths for the handshake.
The HTTP clients measure delivery of the response payload.

## Cases

| Case directories | Mechanism | Affected traffic |
| --- | --- | --- |
| `fabric_control` | Healthy service | None |
| `fabric_spine1`, `fabric_spine2` | Forwarding loss at one spine | API requests whose forward path uses that spine |
| `fabric_replica1`, `fabric_replica2` | Slow processing on one replica | Requests to that API replica |
| `fabric_uplink1`, `fabric_uplink2` | UDP cross traffic fills a shared uplink queue | API and catalog responses that traverse the affected egress |
| `fabric_prefix1`, `fabric_prefix2` | Forwarding loss for one destination prefix | Requests to the API and catalog replicas in that rack |

The spine cases use the selective packet loss symptoms in
[Pingmesh, section 5.2](https://www.microsoft.com/en-us/research/wp-content/uploads/2016/11/pingmesh_sigcomm2015.pdf).
The emulated loss targets a traffic class while both routing paths remain
installed. Cases use one fault at a time.

## Public observations and scoring

- `network_inventory` shows the racks, routers, links, hosts, and services.
- `request_metrics` shows healthy and incident measurements by service, client
  rack, replica rack, or replica. It reports counts, timeouts, and latency for
  completed requests. It also provides request IDs for examples.
- `trace_requests` shows the packets observed for up to 12 request IDs.
  It includes measured server processing time when the replica logs a request.
- `http_probe` sends up to six fresh requests from one managed client to one
  replica. The tool returns latency, timeouts, observed TCP paths, and
  available server processing time. Each run allows up to eight probes.
- `device_observations` shows routes, BGP peer state, interface counters, and
  queue activity. The operator can query only managed devices.

The walkthrough has 32 calls and 60 seconds. It uses the same tool broker
as other GrayNet agents. Fault settings, raw captures, and expected answers
stay in evaluator records.

The evaluator checks baseline, incident, and recovery before scoring.
A request misses its deadline if it fails or exceeds the larger of 30 ms
and three times the healthy p95 latency. The p95 is the latency at or below
which at least 95% of requests finish. A case has a service violation when
at least 10% of requests miss the deadline in each of its three incident
windows. The results retain the measured latency and miss fraction separately.

The live run uses a checklist judge. It grades service impact, affected
traffic, location, cause, and use of evidence. The judge reads the diagnosis,
the observations it cites, and a private reference answer. It answers each
applicable question with yes or no and gives its reason. A correct guess
without supporting observations loses credit on the evidence questions. In a
prefix loss case, packet traces can support location and cause. The exact
prefix also needs a route citation.

GrayNet gives each applicable category equal weight and calculates a mark out
of 100. A fault case passes with at least 70 points and a correct,
evidence-backed account of the service impact, location, and cause. A healthy
case uses the impact and evidence questions. To pass, the agent must show that
service met the requirement and avoid claiming a fault without evidence.
The scripted walkthrough uses the rule-based checks.

## Run Codex against a live lab

Use the same clean source revision on the controller and the Linux lab.
Build the workload image on the lab as described below. Codex runs on the
controller with its evaluation login in `~/.codex-eval`. The lab handles
deployment, tool calls, case validation, and cleanup. The MCP bridge sends
tool requests over a strict SSH connection with forwarding disabled. After
cleanup, the controller runs the checklist judge without tools. By default it
uses `gpt-6-astra` with medium reasoning effort.

```sh
.venv/bin/python -m graynet run-case cases/fabric_prefix1 \
  --lab-ssh pial-graynet \
  --lab-hostname ms0927.utah.cloudlab.us \
  --lab-checkout /users/Pial/CS538/GrayNet \
  --output /Users/pial/Projects/CS538/graynet-runs/live-prefix-example
```

Run the command on the controller. The local output contains the score,
observations, and ATIF trajectory. The lab also saves a run record under
`graynet-runs/live-fabric` beside its checkout. Fresh probe results stay
separate from the measurements used to admit a case.

## Grade saved runs

Run `judge-fabric` on the controller with the same evaluation login. Pass the
original run directories and a new output directory. The command uses saved
diagnoses and observations, so it does not start a lab or rerun agents.

```sh
.venv/bin/python -m graynet judge-fabric /path/to/run-one /path/to/run-two \
  --output /path/to/grades
```

The original runs stay intact. The new directory contains `summary.json` and
a folder with the checklist answers and reasons for each run.

## Run the scripted walkthrough

On the Linux lab host, build the workload image after building
`graynet-host:0.1` from `docker/hosts`. Then run one case at a time from the
GrayNet checkout. Use a new output directory for every attempt.

```sh
sudo docker build -t graynet-fabric-host:0.1 docker/fabric
sudo .venv/bin/python -m graynet walk-fabric-case cases/fabric_spine1 \
  --output /users/Pial/CS538/graynet-runs/fabric-spine1-example
.venv/bin/python -m graynet check-trajectory \
  /users/Pial/CS538/graynet-runs/fabric-spine1-example/agent/trajectory.json
```

Use `validate-case` to run the validation phases on their own.
Both commands work without model credentials.

## Review a recording

Use only a copy of `review/packet.json` for a blind review.
It contains the incident, tool descriptions, and public observations in
tool-call order. Keep the diagnosis and score in the full run. The reviewer can first
compare the service windows, then trace affected and healthy examples, and
finally check the device observations before recording a conclusion.

The full run also contains the agent's ATIF trajectory in
`agent/trajectory.json` and a rendered view in `agent/trajectory.md`.
For live runs, the checklist mark and verdict are in `result.json` under
`run.evaluation`. The full judgment is in `evaluator/judge/`. The rule-based
checks are in `evaluator/fabric-score.json`. The evidence used to admit the
case is in `evaluator/evidence.json`.

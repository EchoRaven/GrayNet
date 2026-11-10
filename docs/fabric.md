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

## Run a complete fabric evaluation

Run GrayNet on a Linux host with Docker and Containerlab. The network, agent,
tools, judge, and results all run on that host. The command is the same on a
local machine and a VM. If you use a VM, connect to it and run the command
there. GrayNet does not need SSH for this workflow.

Install the Python dependencies with `uv sync --locked` and build the workload
images described below. Install the current driver's CLI on the same host,
where the user running GrayNet can find it on `PATH`. Supply the evaluation
login's `auth.json` with `--auth-file`, or set `GRAYNET_AUTH_FILE`.
Use an absolute path with `sudo`, which can remove environment variables.
The fabric driver requires a ChatGPT OAuth login. It uses the directory
containing that file as its account directory, with no default-account or
API-key fallback.

Run this command from the repository root on the Linux host:

```sh
sudo .venv/bin/python -m graynet run-case cases/fabric_prefix1 \
  --auth-file /absolute/path/to/evaluation/auth.json \
  --output ../graynet-runs/prefix-example
```

The runner checks authentication before deploying the network. It measures a
healthy baseline, injects the fault, and checks the resulting service impact.
The agent then queries bounded network tools through a local MCP socket.
After recovery and cleanup, the judge scores the diagnosis without access to
network tools. By default, the judge uses `gpt-6-astra` with medium reasoning
effort. The output directory contains the run record, evidence, diagnosis,
judge verdict, and ATIF trajectory. A host lock prevents simultaneous fabric
deployments. Fresh probe results stay separate from case-admission measurements.

### Optional remote execution

Use the remote adapter only when you want to keep the agent and judge on a
controller while running the network on a separate host. The native command
above does not use this adapter. For the remote adapter, use the same clean
source revision on both hosts and build the workload images on the lab host.

```sh
.venv/bin/python -m graynet run-case cases/fabric_prefix1 \
  --lab-ssh lab-host \
  --lab-hostname lab.example.org \
  --lab-checkout /srv/graynet \
  --auth-file /absolute/path/to/evaluation/auth.json \
  --output ../graynet-runs/live-prefix-example
```

Replace the example SSH alias, verified hostname, checkout path, and login path
with your own values. Run the command on the controller. The adapter sends MCP
tool requests over SSH with forwarding disabled, while the lab handles network
deployment, case validation, and cleanup.

The remote Python defaults to `.venv/bin/python` relative to the checkout.
Use `--lab-python` to select another executable, such as
`/srv/graynet-env/bin/python`. Use `--lab-output-root /srv/graynet-results`
to choose an absolute directory for remote run records.

The controller output contains the score, observations, and ATIF trajectory.
By default, the lab also saves a run record under `graynet-runs/live-fabric`
beside its checkout.

## Grade saved runs

Run `judge-fabric` with the evaluation login. Pass the
original run directories and a new output directory. The command uses saved
diagnoses and observations, so it does not start a lab or rerun agents.

```sh
.venv/bin/python -m graynet judge-fabric /path/to/run-one /path/to/run-two \
  --auth-file /absolute/path/to/evaluation/auth.json \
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
  --output ../graynet-runs/fabric-spine1-example
.venv/bin/python -m graynet check-trajectory \
  ../graynet-runs/fabric-spine1-example/agent/trajectory.json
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
## Edge incidents

The cases in `environments/fabric_edge` use the same HTTP workload and alert.
Two transit routers carry traffic between the client sites and service racks.
The transit routers have a BGP peering link. Both links into the first client
site have fixed capacities throughout the run. The link from `spine1` carries
45 Mb/s and the link from `spine2` carries 80 Mb/s.

| Case directory | What changes | What the evaluator checks |
| --- | --- | --- |
| `edge_backup_congestion` | Bulk traffic congests the primary path. A prefix withdrawal moves traffic onto the smaller backup. | BGP stays established. The selected route changes, congestion moves to the backup, and HTTP misses increase. |
| `edge_route_leak` | A transit router exports a client prefix to its peer. The peer prefers the new path and sends existing bulk traffic onto the smaller link. | The original prefix owner remains the same. The new AS path is selected and queues fill. Restoring the original policy recovers service while the bulk sender runs. |
| `edge_short_bursts` | The sender replaces smooth traffic with short bursts at the same planned mean rate. | Routes stay stable and the queue fills and drains. Enough windows show service impact. Returning to smooth traffic recovers service. |

The backup case uses the event sequence in Cloudflare's August 2025 report.
The route leak uses the relationship between the route origin, the router that
exported it, and the peer that accepted it from the January 2026 report. The
FRR policy uses lab prefixes and AS numbers. The observed production BGP
updates show the original AS at the end of the leaked path. The lab generates
its own traffic. [Backup path incident](https://blog.cloudflare.com/cloudflare-incident-on-august-21-2025) ·
[Route leak report](https://blog.cloudflare.com/route-leak-incident-january-22-2026) ·
[Public BGP updates](https://stat.ripe.net/data/bgplay/data.json?resource=2a03%3A2880%3Af17c%3A%3A%2F48&starttime=2026-01-22T20%3A24%3A00&endtime=2026-01-22T20%3A55%3A00)

The burst case uses 64 consecutive ingress byte counts from the public
Millisampler data. The fixture gives the source file, checksum, field, and
starting index. The sender scales the byte counts to fit the lab and uses
ten milliseconds per sample. The smooth comparison sends the same planned
volume over the same period. [Millisampler data](https://github.com/facebookresearch/Millisampler-data) ·
[Replay fixture](../environments/fabric_edge/burst_profile.json)

For each case, the benchmark measures a quiet baseline, an earlier interval
with bulk traffic, the incident, and recovery. The agent can compare the
baseline, earlier, and incident intervals. The `route_history` view reports
candidate and selected BGP paths for one router. The `queue_history` view
reports per-window counters for offered and transmitted traffic.
The `queue_timeline` tool returns timestamps for one window so the agent can
compare queue behavior with request times.
The judge requires evidence that connects the initiating event to the
congestion and service impact.

An edge case needs at least 5% deadline misses in three of five incident
windows. The earlier smooth interval and recovery must meet the median
service requirement. The burst case also requires the queue to stop dropping
packets when the sender switches back to smooth traffic.

Use the live command above with an edge case directory. Rebuild the workload
image on the Linux host first. The image includes the traffic sender.

## Three-site incidents

The `multisite` fabric has 18 FRR routers. Each site has two access routers,
two spines, and two border routers. Two backbone paths connect each pair
of sites. Each site has two client groups and two service replicas. The
HTTP workload runs across all sites while a background transfer shares the
backbone.

| Case directory | Change |
| --- | --- |
| `multisite_control` | Routing and workers stay healthy. |
| `multisite_detour` | A border router withdraws client prefixes from its local spines. The same traffic moves onto a smaller backbone link. |
| `multisite_worker_stall` | A request pattern holds the HTTP worker slots in the classification stage. |
| `multisite_overlap` | Both changes occur. Some requests share both causes. |

The four cases use the same alert, workload, service requirement, and
tools. The evaluator measures groups affected by routing only, workers
only, both, or neither. It checks the return path, queue counters, and
worker state. Degraded runs must exceed 5% HTTP deadline misses in all
three incident windows. An affected group must miss at least half of its
requests. A group that should stay healthy must miss no more than 3.5%.
For the combined case, the evaluator removes each fault separately,
measures the remaining impact, then restores both components.

The lab follows the June 2024 report's two independent causes. It uses an
FRR export policy change to model the shift in backbone traffic. A small
HTTP service models the request classification stall with a fixed worker
pool. The lab uses its own topology, rule, and timing. It does not use
Cloudflare's traffic or reproduce its internal implementation.
[Cloudflare incident report](https://blog.cloudflare.com/cloudflare-incident-on-june-20-2024)

The operator can compare client and replica pairs in `request_metrics`,
trace requests from both phases, inspect the selected routes and queues,
and query application stage counters with `service_workers`. The
checklist scores each cause separately and requires evidence for its
location, mechanism, and scope. Use the same live run command with one of
the case directories above. Rebuild the workload image on the Linux host first.

## Connection pool incidents

Each site sends bursts of HTTP queries over persistent connections to its
catalog service. The two response paths each start at 16 Mb/s. The
evaluator establishes an even split of idle connections from packet
captures. The application selects from that pool without path information.
The service requirement allows 5% of queries to miss 180 ms, including
time spent waiting for the client to send a query.

| Case directory | Change |
| --- | --- |
| `pool_steady` | The pool uses the most recently completed connections and both paths stay at their normal rate. |
| `pool_random` | One path slows during warmup. The affected pool selects available connections at random. |
| `pool_sustained` | The same warmup slowdown occurs. The affected pool keeps choosing the most recently completed connections. |

The evaluator restores the link rate before measuring the incident. It
checks forwarding, observed response paths, and deadline misses in all
three sites. After diagnosis it changes connection selection on the
existing pool and checks recovery. The application and workload are a
small model of the interaction between connection reuse and link
selection in TAO. The lab uses a temporary link capacity reduction and
HTTP query bursts. [Meta incident report](https://engineering.fb.com/2014/11/14/production-engineering/solving-the-mystery-of-link-imbalance-a-metastable-failure-state-at-scale/)

The operator can compare query metrics by site, inspect query completions
and connection ports, and compare the routes and queues across intervals.
The tools return observed paths and measurements. The rubric requires a
diagnosis that explains which query group was affected, where responses
concentrated, and why that load continued after capacity recovered.
Rebuild the workload image on the Linux host before running these cases.

## Anycast DNS route changes

The three sites serve two resolver addresses from the same /24 prefix.
Clients send real DNS queries. The evaluator traces the packets and
records the BGP routes at each router.

| Case directory | Change |
| --- | --- |
| `dns_control` | Queries reach the local site and meet their deadline. |
| `dns_leak` | A transit router exports the peer's /24 route. One client group uses the longer path for both addresses. |
| `dns_hijack` | An unauthorized router announces a /32 for one resolver address and discards matching packets. |
| `dns_overlap` | The leaked /24 sends a client group into transit where the /32 takes precedence. The first resolver times out and the second replies slowly. |

The overlap case records what happens when each announcement is
withdrawn on its own. DNS telemetry shows latency and timeouts for each
client and address. The agent can inspect recorded route paths, trace DNS
queries, and send fresh queries. The rubric requires the agent to explain
how the two announcements interact and which client groups they affect.

The lab models the route leak and hijack described in the June 2024
incident. It uses private test addresses, local resolver origins, and a
steady overlap to measure the impact of each route. The production
incident also included periods when the more specific route changed.
[Cloudflare DNS incident report](https://blog.cloudflare.com/cloudflare-1111-incident-on-june-27-2024)

## Delayed control plane failover

The maintenance system accepts a request for one site and dispatches by
job group. Two routing jobs at different sites share that group. The lab
suspends both BGP processes while leaving the physical links and Linux
forwarding active. Peers keep their learned routes until their hold
timers expire. The two sites have different hold times, so their traffic
moves onto the backups in sequence.

| Case directory | Change |
| --- | --- |
| `control_plane_short` | Both jobs resume before the hold timers expire. The service stays healthy. |
| `control_plane_expired` | The jobs remain suspended through both expirations. Background transfers congest the backup paths. |
| `control_plane_long_backup` | One more site pair uses a longer backup path. The requests between those sites complete after the deadline. |

The evaluator compares a healthy reference, the interval after the jobs
stop, the transition after one site's peers expire, and the incident.
It checks both directions of each affected site pair and the traffic
that stays healthy. The service requirement allows 5% of requests to
miss 40 ms. The evaluator checks three windows before the change and
three during the incident, then resumes the jobs and verifies recovery.
The tools expose maintenance requests and receipts, process and link
state, peer histories, queue counters, and HTTP measurements.

Each site's regular monitoring poll uses an HTTP request over the
backbone. If the request misses its deadline, the tool reports the
last record that arrived and its timestamp. The separate management
snapshots stay available during the incident.

The lab models the sequence of delayed route loss and reduced network
capacity described in Google's 2019 incident. It uses BGP hold timers
and a small shared job group to produce that sequence.
[Google incident report](https://status.cloud.google.com/incident/cloud-networking/19009)

Use the live run command above with one of the control plane case
directories. Rebuild the workload image on the lab first.

## Database failover after a partition

Each site has a PostgreSQL database and a frontend. Frontends send
commits to the current writer and read from their regional database.
The lab briefly disconnects the writer's site from both other sites.
It records connectivity before, during, and after the interruption.

| Case directory | Result after connectivity returns |
| --- | --- |
| `replica_partition_control` | The writer stays in place and both replicas catch up. |
| `replica_partition_promotion` | The writer moves. The original site sends commits over the WAN and reads older data from the former writer. |
| `replica_partition_read_fence` | The writer moves and commits still cross the WAN. The read pool serves current data. |
| `replica_partition_mixed_reads` | Commits slow down in the original site. In a different site, only reads sent to the former writer return older data. |

The evaluator checks the version returned by each read against the last
acknowledged publication. It measures SQL statements from each frontend
and compares commit times with that frontend's baseline. Each phase
starts with three warmup commits at the writer's site. The evaluator
records the warmup separately from the measured windows. It then
rebuilds the former writer and verifies service recovery.

The lab uses PostgreSQL streaming replication and a scripted promotion
to model how a network interruption can change database placement and
leave copies with different write histories. GitHub used MySQL and
Orchestrator during the 2018 incident. [GitHub incident report](https://github.blog/news-insights/company-news/oct21-post-incident-analysis/)

On the Linux host, install the pinned PostgreSQL image.

```sh
sudo docker pull postgres@sha256:665dc7b37ac52a17e298511414c21d23ffa4e6a6ef6225b3e5d59c7afb35e994
```

Use the live run command above with a database case directory.

## Forwarding updates for readmitted addresses

The catalog client and server each use an established address and a
secondary address. The lab withdraws and readmits the secondary
routes in sequence. During selected updates, it pauses the process
that installs routes in the kernel. BGP sessions stay established.

| Case directory | What the evaluator measures |
| --- | --- |
| `programming_control` | Both readmitted routes reach the kernel and all traffic works. |
| `programming_forward` | Some SYN packets to the readmitted service address stop at one spine. |
| `programming_return` | Some SYN-ACK replies to the readmitted client address stop at one spine. |
| `programming_both` | Both gaps occur. Reply failures continue after the forward route recovers. |

The evaluator compares the same address pairs before the updates,
during the incident, and after recovery. It checks that each affected
address pair also has successful connections through the other spine.
The tools show which direction reached each device and whether the
device learned and installed the relevant route.

The lab models how existing routes can remain usable while new
forwarding updates fail. It uses FRR and Linux to model this behavior
from the May 2024 Google Cloud networking incident.
[Google Cloud incident report](https://status.cloud.google.com/incidents/xVSEV3kVaJBmS7SZbnre)

## Negative DNS answers after an update

The three sites run Unbound resolvers. Two authorities publish the same
service names during baseline. Each resolver forwards queries for a
zone to its configured authority. The evaluator compares client
responses, direct authority responses, and packets between them.

| Case directory | What the evaluator measures |
| --- | --- |
| `dns_cache_control` | All lookups succeed. |
| `dns_cache_cached` | One resolver keeps answering NXDOMAIN for catalog after both authorities restore the record. |
| `dns_cache_authority` | One authority still lacks inventory. Resolvers that query it receive fresh NXDOMAIN replies. |
| `dns_cache_both` | Both effects occur. Restoring inventory leaves the cached catalog reply in place. |

The lab uses a short lifetime for positive catalog records and a longer
lifetime for negative catalog replies. The inventory zone uses a zero
lifetime so the evaluator can observe fresh upstream queries. The case
models the effects of incomplete DNS data and cached negative answers
described in GitHub's July 2026 report.
[GitHub incident report](https://github.blog/news-insights/company-news/github-availability-report-july-2026/)

Build the resolver image on the Linux host after building the fabric image.

```sh
sudo docker build -t graynet-fabric-cache:0.1 docker/fabric-cache
```

## Signed DNS denial after an update

BIND serves three versions of a signed zone. During the update, a
query for a missing name gives Unbound a signed interval that describes
which names are absent. After BIND publishes a name within the interval,
Unbound can still use the earlier proof to answer NXDOMAIN for that
name. A name published outside the interval still resolves.

The cases compare healthy lookups, a retained reply for one exact name,
reuse of a signed interval, and both failures together. The evaluator
checks the signed proof and captures queries between the resolver and
authority. In the combined case, clearing the reply for the exact name
must leave the signed denial in place.

Build the signed DNS image on the Linux host after building the resolver image.

```sh
sudo docker build -t graynet-fabric-dnssec:0.1 docker/fabric-dnssec
```

## TCP connections after a worker handoff

Two workers use the same client address through a shared gateway. The
first worker makes requests before handing the address to the second.
The second worker uses some of the same ports and some fresh ports. Other
clients and a second API replica provide comparisons.

In the combined case, the first worker's FIN stops at the access router.
The replica keeps the earlier socket. When it receives a SYN for that
same tuple, it replies with a challenge ACK. The gateway blocks the ACK.
The evaluator checks the close packet, the socket state, the blocked ACK,
and recovery on the same ports after the gateway lets the ACK through.

Google observed a similar failure after port reuse through a managed
network proxy. The lab uses an address handoff and packet filtering to
reproduce the TCP behavior described in the report.
[Google Cloud incident report](https://cloud.google.com/blog/products/networking/the-three-layer-gke-network-mystery)

## Replies after a change of translator

The worker opens an HTTP connection through one destination translator.
After the server accepts an upload, the worker sends the body through
another translator. Replies still pass through the first translator.
Linux connection tracking checks each acknowledgment against the bytes
that translator observed.

The cases compare successful uploads with resets and timeouts. A reply
that fails tracking can leave with the backend's address. The client
then resets the unexpected connection. If the translator discards the
reply, the upload times out. The combined case produces both outcomes
for different virtual service addresses. GETs and direct uploads provide
working comparisons.

The evaluator checks the addresses and sequence numbers on both sides
of the translators. It also checks recovery after enabling permissive
tracking while the forward path still changes. The lab reproduces the
translation and reset behavior reported in the Kubernetes investigation.
It uses a controlled path change to give the first translator an
incomplete view of the upload.
[Kubernetes investigation](https://v1-32.docs.kubernetes.io/blog/2019/03/29/kube-proxy-subtleties-debugging-an-intermittent-connection-reset/)

## Incomplete HTTP responses with status 200

The replicas run Hyper from the upstream source before and after its
buffer flush fix. Each client requests small and large bodies with GET
and POST. In the affected case, one replica closes large POST responses
before sending the declared body. GET responses, small POST responses,
and the other replicas provide comparisons.

The evaluator compares the client's received bytes with actual server
socket writes and connection termination packets. It also repeats the
workload after restoring the fixed library. The handler leaves the
incoming POST body unread and writes through one buffer at a time. A small socket
send buffer makes the flush condition reproducible in this lab.
[Cloudflare investigation](https://blog.cloudflare.com/hyper-bug/),
[upstream fix](https://github.com/hyperium/hyper/pull/4018)

Build both images on the Linux host.

```sh
sudo docker build -t graynet-http-body:previous docker/http-body
sudo docker build -t graynet-http-body:fixed \
  --build-arg REVISION=f41c288d1f3a31c6aeed62add5585f62a4a1204d docker/http-body
```

## Failed checks and removal of working capacity

The health-feedback cases use the three-site fabric. A separate supervisor
checks catalog replicas and updates HAProxy membership. The replicas have
four, one, and one connection slots. Every measurement window sends the same
24 requests, and each request should complete within 800 ms.

In the affected case, the supervisor's source-site spines learn a check
address through BGP but do not install its forwarding route. The ordinary
service address still works. Failed checks cause the supervisor to exclude
the functioning four-slot replica. The remaining replicas queue the workload,
and requests exceed the latency requirement.

Admission checks compare repeated healthy and incident measurements. They
require established BGP sessions, a measured forwarding gap, working direct
service requests, failed supervisor checks, and actual load-balancer queues.
Recovery first restores membership while leaving the checking path broken.
It then enables exclusion again before restoring forwarding. Public tools
expose request measurements, health-check records, membership, queue
statistics, direct probes, routing history, and captured TCP headers.

The case follows the capacity-removal mechanism in the
[AWS October 2025 incident report](https://aws.amazon.com/message/101925/).
AWS reported delayed network propagation, incorrect health failures,
automatic availability-zone failover, and insufficient remaining capacity.
The lab uses FRR and HAProxy instead of AWS's internal systems. It reproduces
a persistent checking-path gap and membership exclusion. It does not
reproduce DNS failover, AWS fleet size, or overload of the health-check
subsystem itself.

Pull the pinned helper image on the Linux host before running these cases.

```sh
sudo docker pull haproxy:3.0-alpine@sha256:1c15903c50d5510dcc01de755049e7015a6dd3f35bb2dc4582e888116cb71d8f
```

The initial pair is `health_control` and `health_exclusion`. The holdout and
repeat pairs change the supervisor and high-capacity replica sites. Each
matched pair shares its incident report, workload, environment, and tools.

## Delayed checks of healthy catalog replicas

The check-queue cases extend the checking subsystem. Twelve background
discovery endpoints and two catalog replicas share a bounded checking queue
and two workers. Each discovery endpoint has its own HTTP listener. One
small catalog replica has static membership, so reduced capacity can still
serve requests while the managed replicas are excluded.

A forwarding gap blocks the background checking address. The catalog
serving addresses remain reachable. Slow background requests occupy the
checking workers and fill the queue. Catalog checks wait or are dropped,
allowing their most recent successful results to expire. The supervisor
then excludes healthy catalog replicas. The static fallback queues the
same request bursts, causing deadline misses.

Each window contains eight bursts of 24 requests with a 180 ms deadline.
Admission requires working direct service requests, the background
forwarding gap, actual long-running background checks, a full checking
queue, dropped catalog check jobs, and measured service impact. Recovery
restores membership while the checking queue remains overloaded, then
enables exclusion again before repairing forwarding. The tools also expose
check scheduling, completion times, worker use, and health freshness.

The [AWS incident report](https://aws.amazon.com/message/101925/) describes
overload of the checking subsystem and further capacity removal. The lab
uses a bounded FIFO queue to reproduce those effects. Its scheduling policy,
freshness limit, static fallback, and service scale are controlled lab
choices, rather than reconstructions of AWS's private implementation.

## Shared catalog and response investigations

The operations cases run both services in the same three-site network.
Every variant has the same incident report and diagnostic tools. Catalog
requests use the load balancer and checking subsystem described above.
The separate response service uses the Hyper implementation and socket
observations described in the incomplete-response cases.

Each repetition sends 192 catalog requests and 36 response requests.
Catalog requests must return HTTP 200 within 180 ms. Response requests must
return HTTP 200 with the complete declared body within 4000 ms. Fewer than
1% of the combined requests may violate their own service requirement.
The tools report both combined and separate service measurements.

The cases distinguish an operational fault from its service impact. With
64 checking workers, the background forwarding gap causes failed discovery
checks but leaves catalog checks fresh and serving capacity available.
With two workers, the same gap causes checking starvation, replica
exclusion, and catalog queue delays. An independent response fault closes
large POST responses from one replica before sending the declared body.
The combined variants require the investigator to consider both services.

Admission checks validate each service separately, including client byte
counts, server socket writes, checking activity, and forwarding state.
They repeat the measurements after repairing each active fault separately
and after restoring both services. The reference investigation uses the
same tools as an agent. The rubric requires both causes when both affect
service, and rejects unsupported claims that an incidental fault caused
the measured service failure.

The environment combines mechanisms from the
[AWS report](https://aws.amazon.com/message/101925/) and the
[Cloudflare Hyper investigation](https://blog.cloudflare.com/hyper-bug/).
The joint incident is a controlled experiment, rather than a reproduction
of one historical outage. Worker capacity, workload proportions, and
service thresholds are lab choices.

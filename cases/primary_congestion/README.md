# Primary-path congestion case

This is GrayNet's first live case. Two FRR routers have a preferred and a backup eBGP link. The user and load-generator flows both cross the preferred link. That link has a 40 Mbps shaper in every phase. During the incident, a separate host sends 35 Mbps of UDP cross traffic; the user-facing TCP flow should slow down without a routing outage. Recovery stops only the competing flow.

```text
user-client ── r1 ══ preferred 40 Mbps ══ r2 ── user-server
                ╚════ backup link ═══════╝
load-client ──┘                       └── load-server
```

The private manifest defines the workload, fault, answer key, and acceptance thresholds. The agent receives the shared `environments/two_path/incident.md` report and this case's `environment.md` operational context. The driver supplies general investigation instructions. Deployment files and injector controls stay on the host.

## Run on Linux

Requires the Linux dependencies and locked Python environment in the root README.
The tested environment is an arm64 Ubuntu 24.04 OrbStack VM with Containerlab
0.79.0, Docker 29.1.3, and FRR 10.4.1. The shared topology and FRR configs are
under `environments/two_path/`. From the repository root:

```sh
sudo docker build -t graynet-host:0.1 cases/primary_congestion/hosts
sudo docker build -t graynet-codex:0.1 -f docker/codex/Dockerfile .
sudo .venv/bin/python -m graynet check-case cases/primary_congestion
sudo .venv/bin/python -m graynet validate-case cases/primary_congestion
sudo .venv/bin/python -m graynet run-case cases/primary_congestion --agent codex --auth-file /absolute/path/to/auth.json
```

`validate-case` deploys the lab, waits for both BGP sessions, starts the two servers, measures five user-throughput samples in each phase, checks routing and reachability, and removes the lab after recovery. Validation outputs go under `diagnostics/validation/<case-id>/`; agent evaluations go under `results/runs/<case-id>/`. In either layout, `result.json` holds the evaluation summary and `evaluator/evidence.json` holds raw samples and network checks. The command exits nonzero if deployment fails, the injected degradation is not repeatable, routing or basic connectivity fails, or recovery is incomplete.

`smoke-case` adds a scripted diagnostic pass while the incident is active. It queries only BGP peers, the route to the server, primary-link queue counters, and a short throughput probe, then submits a structured diagnosis for the independent scorer. This checks the tool and scoring path; it is **not** an LLM baseline. Its diagnostic calls are included in the JSON trace.

`run-case` evaluates Codex using an isolated agent container and an external tool broker.
The backend extends the sustained fault's duration to cover the agent deadline
and measurement windows, and records the actual duration. It rejects faults
that end during diagnosis rather than silently restarting them. It checks
service impact throughout the agent window before scoring.

The [healthy control](../healthy_control/README.md) uses the same network,
incident report, context, tools, and service workload without competing traffic.

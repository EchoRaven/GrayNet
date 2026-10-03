# Matched healthy control

This case uses the same topology, FRR configs, workload, operational context,
incident report, and tools as `primary_congestion`. It starts no competing flow.
Throughput must remain close to baseline during the nominal incident, the agent
investigation, and recovery.

It checks false alarms: a reported slowdown or a normal link shaper is not proof
of a fault. It is not a separate topology or a new fault mechanism.

```sh
sudo .venv/bin/python -m graynet run-case cases/healthy_control --agent codex --auth-file /absolute/path/to/auth.json
```

Run sequentially with the congestion case; both use the same lab name.

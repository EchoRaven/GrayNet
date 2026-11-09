Three sites host API clients and replicas. Clients can reach each
replica through the routed fabric. Two client workers at one site use
an address that can move between workers through a shared gateway.

The service requires a complete HTTP response within 2.7 seconds.
At least 5% of requests must miss in each of three windows for a
service violation. Operators can inspect request measurements, packet
headers at multiple devices, and socket state at the service replicas.

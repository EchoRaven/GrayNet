The three sites have redundant backbone links and catalog replicas.
Clients send HTTP requests to each replica while background transfers
share the backbone. The routing service on each border router maintains
its BGP sessions. The maintenance system groups related routing jobs and
accepts requests for a single site.

The monitoring system keeps a healthy reference and successive
measurement intervals. Operators can inspect peer and forwarding
snapshots, process state from the management network, change records,
and captured requests. You can also send fresh HTTP probes.

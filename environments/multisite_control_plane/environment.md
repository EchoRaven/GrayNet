The three sites have redundant backbone links and catalog replicas.
Clients send HTTP requests to each replica while background transfers
share the backbone. The routing service on each border router maintains
its BGP sessions. The maintenance system groups related routing jobs and
accepts requests for a single site.

The monitoring system keeps a healthy reference and successive
measurement intervals. The regular collectors poll across the same
backbone as the application. Operators also have process, peer, and
forwarding snapshots through a separate management channel. Change records,
captured requests, and fresh HTTP probes are available.

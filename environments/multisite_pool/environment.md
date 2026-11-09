Each of three sites has a query client and a catalog service. Clients send
bursts of requests over persistent HTTP connections. Each site has two
equal cost routes between the client and service racks. The service
deadline includes time spent waiting at the client before a query starts.

The monitoring system retains a healthy reference, a warmup interval
before the alert, and measurements after the alert. Compare the sites
and intervals. Use request measurements, connection traces, and router
observations to explain whether degradation persists and why.

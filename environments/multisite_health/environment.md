The catalog service has replicas at IAD, ORD, and SJC. Clients at each site send requests through one HTTP load balancer. Each request should complete with HTTP 200 within 800 ms. The permitted miss fraction is below 25% in every measured window.

The load balancer distributes work according to each replica's configured capacity. A separate supervisor checks the replicas over HTTP and updates their membership. The inventory contains the service addresses, check addresses, supervisor location, and capacity settings. The check address and serving address can differ.

You can read request measurements, load-balancer statistics, health-check results, direct probes, and routing history. Router packet observations are also available. Baseline and incident measurements use the same request workload. Diagnose the reported interval, and distinguish observations from conclusions. You do not need to change the network or repair the service.

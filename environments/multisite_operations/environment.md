The network connects IAD, ORD, and SJC through redundant paths. Clients at each site use a catalog service and a separate response service.

Catalog requests pass through an HTTP load balancer. They must return HTTP 200 within 180 ms. Two replicas have automatic membership, and a smaller replica has static membership. A supervisor checks the managed replicas and background discovery endpoints through a shared worker pool. The inventory gives its capacity, queue, timing, and freshness settings.

The response service has a replica at every site. Clients make small and large GET and POST requests. A request succeeds when HTTP 200, the declared body length, and the received body agree, and completion takes at most 4000 ms.

Each measurement repetition sends 192 catalog requests and 36 response requests. Fewer than 1% of those requests may miss their service-specific requirement. Baseline and incident records use the same workloads. Diagnostic tools provide both services' measurements, checking records, routing, packet observations, and socket calls. These sources are available in every variant. Some tools return bounded results and report truncation. Network inventory is context, rather than evidence of an incident.

The task is diagnosis. Explain service impact and its cause, including any independent causes supported by the observations. Leave unobserved details uncertain. Do not change or repair the system.

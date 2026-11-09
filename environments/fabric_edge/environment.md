Two client sites reach two service racks through redundant transit routers.
The transit routers have a separate BGP peering link. Both service racks host
an API replica and a catalog replica. Bulk transfers share the network with
HTTP. Link capacities and routing policy can differ across paths.

The monitoring system retains a healthy reference, an earlier interval, and
the latest incident interval. The measurements in each interval precede any
probes you send. Report uncertainty when the evidence does not establish a
cause.

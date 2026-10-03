# Network operations context

The managed devices are FRR routers `r1` and `r2`, and Linux hosts
`user-client` and `user-server`. The service sends TCP traffic from
`10.1.0.2` to `10.2.0.2`. Under the standard single-flow workload, healthy
throughput is normally about 40 Mbps; the service expectation is at least
32 Mbps. Idle ping RTT is normally about 10 ms. RTT and queue occupancy can
increase during the standard TCP workload, even in normal operation. Use
`healthy_reference` for measured normal observations under that workload;
compare like measurement types rather than treating idle RTT as a loaded
latency target. An established routing session or successful ping does not,
by itself, establish acceptable service performance.

| Device/interface | Address | Neighbor |
| --- | --- | --- |
| user-client:eth1 | 10.1.0.2/24 | r1:eth1 |
| r1:eth1 | 10.1.0.1/24 | user-client:eth1 |
| r1:eth2 | 10.3.0.1/24 | background-traffic network |
| r1:eth3 | 10.12.0.1/30 | r2:eth1 |
| r1:eth4 | 10.12.1.1/30 | r2:eth2 |
| r2:eth1 | 10.12.0.2/30 | r1:eth3 |
| r2:eth2 | 10.12.1.2/30 | r1:eth4 |
| r2:eth3 | 10.2.0.1/24 | user-server:eth1 |
| r2:eth4 | 10.4.0.1/24 | background-traffic network |
| user-server:eth1 | 10.2.0.2/24 | r2:eth3 |

The routers use eBGP (AS 65001 and 65002) over both inter-router links.
Normal routing prefers the 10.12.0.0/30 link. Managed interfaces can be
inspected through the network tools. Background workload controllers are
not managed devices. Interface counters still show the traffic they send.

Use a device/interface identifier, such as `r1:eth1`, to identify a faulty
component. You may also identify a link by both endpoints. Do not change
network configuration; this task is diagnosis only. Describe the mechanism
in plain language and cite observations from your investigation.

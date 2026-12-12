# Network operations context

The managed network has 70 FRR routers (`r01` to `r70`) and two Linux hosts,
`user-client` and `user-server`. The service sends TCP traffic from `10.1.0.2` to `10.2.0.2`.
`user-client` attaches to `r53` and `user-server` attaches to `r30`.

Under the standard single-flow workload, healthy throughput is normally approximately 40 Mbps.
The service expects throughput to remain within 20% of its measured healthy reference under the same workload.
Compare repeated samples to distinguish degradation from normal variation.
Idle ping RTT is normally approximately 10 ms.
The standard TCP workload can increase RTT and queue occupancy during normal operation.
Backbone link capacities differ, and several unmanaged traffic networks share the backbone.
Interface counters still show their traffic.

Use `healthy_reference` to compare measurements under the same workload.
Compare idle ping RTT with idle ping RTT, and loaded TCP RTT with loaded TCP RTT.
Do not use idle RTT as a target for loaded latency.
An established routing session or successful ping alone does not establish acceptable service performance.

Every router is its own BGP autonomous system (AS 65001 for `r01` through AS 65070 for `r70`).
Routers peer over eBGP on every backbone link. Best paths use the shortest AS path, and ties
prefer the peer with the lowest router ID. The forward and return paths need not be the same.
Multiple problems can be present at the same time. Report every cause you can support.

## Backbone links

| Endpoint | Address | Endpoint | Address |
| --- | --- | --- | --- |
| r01:eth1 | 10.200.0.1/30 | r02:eth1 | 10.200.0.2/30 |
| r01:eth2 | 10.200.4.1/30 | r03:eth1 | 10.200.4.2/30 |
| r01:eth3 | 10.200.8.1/30 | r04:eth1 | 10.200.8.2/30 |
| r01:eth4 | 10.200.12.1/30 | r05:eth1 | 10.200.12.2/30 |
| r01:eth5 | 10.200.16.1/30 | r06:eth1 | 10.200.16.2/30 |
| r01:eth6 | 10.200.20.1/30 | r07:eth1 | 10.200.20.2/30 |
| r01:eth7 | 10.200.24.1/30 | r08:eth1 | 10.200.24.2/30 |
| r02:eth2 | 10.200.28.1/30 | r03:eth2 | 10.200.28.2/30 |
| r02:eth3 | 10.200.32.1/30 | r04:eth2 | 10.200.32.2/30 |
| r02:eth4 | 10.200.36.1/30 | r05:eth2 | 10.200.36.2/30 |
| r02:eth5 | 10.200.40.1/30 | r06:eth2 | 10.200.40.2/30 |
| r02:eth6 | 10.200.44.1/30 | r07:eth2 | 10.200.44.2/30 |
| r02:eth7 | 10.200.48.1/30 | r08:eth2 | 10.200.48.2/30 |
| r03:eth3 | 10.200.52.1/30 | r09:eth1 | 10.200.52.2/30 |
| r03:eth4 | 10.200.56.1/30 | r10:eth1 | 10.200.56.2/30 |
| r03:eth5 | 10.200.60.1/30 | r11:eth1 | 10.200.60.2/30 |
| r03:eth6 | 10.200.64.1/30 | r24:eth1 | 10.200.64.2/30 |
| r03:eth7 | 10.200.68.1/30 | r25:eth1 | 10.200.68.2/30 |
| r03:eth8 | 10.200.72.1/30 | r26:eth1 | 10.200.72.2/30 |
| r04:eth3 | 10.200.76.1/30 | r09:eth2 | 10.200.76.2/30 |
| r04:eth4 | 10.200.80.1/30 | r10:eth2 | 10.200.80.2/30 |
| r04:eth5 | 10.200.84.1/30 | r11:eth2 | 10.200.84.2/30 |
| r04:eth6 | 10.200.88.1/30 | r12:eth1 | 10.200.88.2/30 |
| r04:eth7 | 10.200.92.1/30 | r13:eth1 | 10.200.92.2/30 |
| r04:eth8 | 10.200.96.1/30 | r14:eth1 | 10.200.96.2/30 |
| r05:eth3 | 10.200.100.1/30 | r12:eth2 | 10.200.100.2/30 |
| r05:eth4 | 10.200.104.1/30 | r13:eth2 | 10.200.104.2/30 |
| r05:eth5 | 10.200.108.1/30 | r14:eth2 | 10.200.108.2/30 |
| r05:eth6 | 10.200.112.1/30 | r15:eth1 | 10.200.112.2/30 |
| r05:eth7 | 10.200.116.1/30 | r16:eth1 | 10.200.116.2/30 |
| r05:eth8 | 10.200.120.1/30 | r17:eth1 | 10.200.120.2/30 |
| r06:eth3 | 10.200.124.1/30 | r15:eth2 | 10.200.124.2/30 |
| r06:eth4 | 10.200.128.1/30 | r16:eth2 | 10.200.128.2/30 |
| r06:eth5 | 10.200.132.1/30 | r17:eth2 | 10.200.132.2/30 |
| r06:eth6 | 10.200.136.1/30 | r18:eth1 | 10.200.136.2/30 |
| r06:eth7 | 10.200.140.1/30 | r19:eth1 | 10.200.140.2/30 |
| r06:eth8 | 10.200.144.1/30 | r20:eth1 | 10.200.144.2/30 |
| r07:eth3 | 10.200.148.1/30 | r18:eth2 | 10.200.148.2/30 |
| r07:eth4 | 10.200.152.1/30 | r19:eth2 | 10.200.152.2/30 |
| r07:eth5 | 10.200.156.1/30 | r20:eth2 | 10.200.156.2/30 |
| r07:eth6 | 10.200.160.1/30 | r21:eth1 | 10.200.160.2/30 |
| r07:eth7 | 10.200.164.1/30 | r22:eth1 | 10.200.164.2/30 |
| r07:eth8 | 10.200.168.1/30 | r23:eth1 | 10.200.168.2/30 |
| r08:eth3 | 10.200.172.1/30 | r21:eth2 | 10.200.172.2/30 |
| r08:eth4 | 10.200.176.1/30 | r22:eth2 | 10.200.176.2/30 |
| r08:eth5 | 10.200.180.1/30 | r23:eth2 | 10.200.180.2/30 |
| r08:eth6 | 10.200.184.1/30 | r24:eth2 | 10.200.184.2/30 |
| r08:eth7 | 10.200.188.1/30 | r25:eth2 | 10.200.188.2/30 |
| r08:eth8 | 10.200.192.1/30 | r26:eth2 | 10.200.192.2/30 |
| r09:eth3 | 10.200.196.1/30 | r27:eth1 | 10.200.196.2/30 |
| r09:eth4 | 10.200.200.1/30 | r28:eth1 | 10.200.200.2/30 |
| r09:eth5 | 10.200.204.1/30 | r29:eth1 | 10.200.204.2/30 |
| r09:eth6 | 10.200.208.1/30 | r69:eth1 | 10.200.208.2/30 |
| r09:eth7 | 10.200.212.1/30 | r70:eth1 | 10.200.212.2/30 |
| r10:eth3 | 10.200.216.1/30 | r27:eth2 | 10.200.216.2/30 |
| r10:eth4 | 10.200.220.1/30 | r28:eth2 | 10.200.220.2/30 |
| r10:eth5 | 10.200.224.1/30 | r29:eth2 | 10.200.224.2/30 |
| r10:eth6 | 10.200.228.1/30 | r30:eth1 | 10.200.228.2/30 |
| r10:eth7 | 10.200.232.1/30 | r31:eth1 | 10.200.232.2/30 |
| r11:eth3 | 10.200.236.1/30 | r30:eth2 | 10.200.236.2/30 |
| r11:eth4 | 10.200.240.1/30 | r31:eth2 | 10.200.240.2/30 |
| r11:eth5 | 10.200.244.1/30 | r32:eth1 | 10.200.244.2/30 |
| r11:eth6 | 10.200.248.1/30 | r33:eth1 | 10.200.248.2/30 |
| r11:eth7 | 10.200.252.1/30 | r34:eth1 | 10.200.252.2/30 |
| r12:eth3 | 10.201.0.1/30 | r32:eth2 | 10.201.0.2/30 |
| r12:eth4 | 10.201.4.1/30 | r33:eth2 | 10.201.4.2/30 |
| r12:eth5 | 10.201.8.1/30 | r34:eth2 | 10.201.8.2/30 |
| r12:eth6 | 10.201.12.1/30 | r35:eth1 | 10.201.12.2/30 |
| r12:eth7 | 10.201.16.1/30 | r36:eth1 | 10.201.16.2/30 |
| r13:eth3 | 10.201.20.1/30 | r35:eth2 | 10.201.20.2/30 |
| r13:eth4 | 10.201.24.1/30 | r36:eth2 | 10.201.24.2/30 |
| r13:eth5 | 10.201.28.1/30 | r37:eth1 | 10.201.28.2/30 |
| r13:eth6 | 10.201.32.1/30 | r38:eth1 | 10.201.32.2/30 |
| r13:eth7 | 10.201.36.1/30 | r39:eth1 | 10.201.36.2/30 |
| r14:eth3 | 10.201.40.1/30 | r37:eth2 | 10.201.40.2/30 |
| r14:eth4 | 10.201.44.1/30 | r38:eth2 | 10.201.44.2/30 |
| r14:eth5 | 10.201.48.1/30 | r39:eth2 | 10.201.48.2/30 |
| r14:eth6 | 10.201.52.1/30 | r40:eth1 | 10.201.52.2/30 |
| r14:eth7 | 10.201.56.1/30 | r41:eth1 | 10.201.56.2/30 |
| r15:eth3 | 10.201.60.1/30 | r40:eth2 | 10.201.60.2/30 |
| r15:eth4 | 10.201.64.1/30 | r41:eth2 | 10.201.64.2/30 |
| r15:eth5 | 10.201.68.1/30 | r42:eth1 | 10.201.68.2/30 |
| r15:eth6 | 10.201.72.1/30 | r43:eth1 | 10.201.72.2/30 |
| r15:eth7 | 10.201.76.1/30 | r44:eth1 | 10.201.76.2/30 |
| r16:eth3 | 10.201.80.1/30 | r42:eth2 | 10.201.80.2/30 |
| r16:eth4 | 10.201.84.1/30 | r43:eth2 | 10.201.84.2/30 |
| r16:eth5 | 10.201.88.1/30 | r44:eth2 | 10.201.88.2/30 |
| r16:eth6 | 10.201.92.1/30 | r45:eth1 | 10.201.92.2/30 |
| r16:eth7 | 10.201.96.1/30 | r46:eth1 | 10.201.96.2/30 |
| r17:eth3 | 10.201.100.1/30 | r45:eth2 | 10.201.100.2/30 |
| r17:eth4 | 10.201.104.1/30 | r46:eth2 | 10.201.104.2/30 |
| r17:eth5 | 10.201.108.1/30 | r47:eth1 | 10.201.108.2/30 |
| r17:eth6 | 10.201.112.1/30 | r48:eth1 | 10.201.112.2/30 |
| r18:eth3 | 10.201.116.1/30 | r47:eth2 | 10.201.116.2/30 |
| r18:eth4 | 10.201.120.1/30 | r48:eth2 | 10.201.120.2/30 |
| r18:eth5 | 10.201.124.1/30 | r49:eth1 | 10.201.124.2/30 |
| r18:eth6 | 10.201.128.1/30 | r50:eth1 | 10.201.128.2/30 |
| r18:eth7 | 10.201.132.1/30 | r51:eth1 | 10.201.132.2/30 |
| r19:eth3 | 10.201.136.1/30 | r49:eth2 | 10.201.136.2/30 |
| r19:eth4 | 10.201.140.1/30 | r50:eth2 | 10.201.140.2/30 |
| r19:eth5 | 10.201.144.1/30 | r51:eth2 | 10.201.144.2/30 |
| r19:eth6 | 10.201.148.1/30 | r52:eth1 | 10.201.148.2/30 |
| r19:eth7 | 10.201.152.1/30 | r53:eth1 | 10.201.152.2/30 |
| r20:eth3 | 10.201.156.1/30 | r52:eth2 | 10.201.156.2/30 |
| r20:eth4 | 10.201.160.1/30 | r53:eth2 | 10.201.160.2/30 |
| r20:eth5 | 10.201.164.1/30 | r54:eth1 | 10.201.164.2/30 |
| r20:eth6 | 10.201.168.1/30 | r55:eth1 | 10.201.168.2/30 |
| r20:eth7 | 10.201.172.1/30 | r56:eth1 | 10.201.172.2/30 |
| r21:eth3 | 10.201.176.1/30 | r54:eth2 | 10.201.176.2/30 |
| r21:eth4 | 10.201.180.1/30 | r55:eth2 | 10.201.180.2/30 |
| r21:eth5 | 10.201.184.1/30 | r56:eth2 | 10.201.184.2/30 |
| r21:eth6 | 10.201.188.1/30 | r57:eth1 | 10.201.188.2/30 |
| r21:eth7 | 10.201.192.1/30 | r58:eth1 | 10.201.192.2/30 |
| r22:eth3 | 10.201.196.1/30 | r57:eth2 | 10.201.196.2/30 |
| r22:eth4 | 10.201.200.1/30 | r58:eth2 | 10.201.200.2/30 |
| r22:eth5 | 10.201.204.1/30 | r59:eth1 | 10.201.204.2/30 |
| r22:eth6 | 10.201.208.1/30 | r60:eth1 | 10.201.208.2/30 |
| r22:eth7 | 10.201.212.1/30 | r61:eth1 | 10.201.212.2/30 |
| r23:eth3 | 10.201.216.1/30 | r59:eth2 | 10.201.216.2/30 |
| r23:eth4 | 10.201.220.1/30 | r60:eth2 | 10.201.220.2/30 |
| r23:eth5 | 10.201.224.1/30 | r61:eth2 | 10.201.224.2/30 |
| r23:eth6 | 10.201.228.1/30 | r62:eth1 | 10.201.228.2/30 |
| r23:eth7 | 10.201.232.1/30 | r63:eth1 | 10.201.232.2/30 |
| r24:eth3 | 10.201.236.1/30 | r62:eth2 | 10.201.236.2/30 |
| r24:eth4 | 10.201.240.1/30 | r63:eth2 | 10.201.240.2/30 |
| r24:eth5 | 10.201.244.1/30 | r64:eth1 | 10.201.244.2/30 |
| r24:eth6 | 10.201.248.1/30 | r65:eth1 | 10.201.248.2/30 |
| r24:eth7 | 10.201.252.1/30 | r66:eth1 | 10.201.252.2/30 |
| r25:eth3 | 10.202.0.1/30 | r64:eth2 | 10.202.0.2/30 |
| r25:eth4 | 10.202.4.1/30 | r65:eth2 | 10.202.4.2/30 |
| r25:eth5 | 10.202.8.1/30 | r66:eth2 | 10.202.8.2/30 |
| r25:eth6 | 10.202.12.1/30 | r67:eth1 | 10.202.12.2/30 |
| r25:eth7 | 10.202.16.1/30 | r68:eth1 | 10.202.16.2/30 |
| r26:eth3 | 10.202.20.1/30 | r67:eth2 | 10.202.20.2/30 |
| r26:eth4 | 10.202.24.1/30 | r68:eth2 | 10.202.24.2/30 |
| r26:eth5 | 10.202.28.1/30 | r69:eth2 | 10.202.28.2/30 |
| r26:eth6 | 10.202.32.1/30 | r70:eth2 | 10.202.32.2/30 |

## Edge attachments

| Router interface | Address | Attached | Address |
| --- | --- | --- | --- |
| r53:eth3 | 10.1.0.1/24 | user-client:eth1 | 10.1.0.2/24 |
| r30:eth3 | 10.2.0.1/24 | user-server:eth1 | 10.2.0.2/24 |
| r01:eth8 | 10.3.0.1/24 | unmanaged traffic network | |
| r03:eth9 | 10.4.0.1/24 | unmanaged traffic network | |
| r53:eth4 | 10.3.1.1/24 | unmanaged traffic network | |
| r19:eth8 | 10.4.1.1/24 | unmanaged traffic network | |

Identify an affected component with a device/interface identifier, such as `r01:eth1`.
You can also identify a link by its two endpoints.
Do not change network configuration.
This task is diagnosis only.
Describe each mechanism in plain language and cite observations from the investigation.

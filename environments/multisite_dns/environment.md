Three sites each have two DNS client groups. Each site serves the same
two anycast resolver addresses in the 10.88.0.0/24 network. This means
that the same address can reach different replicas depending on routing.
The expected resolver origins are the catalog access routers in the
three sites. Transit peers should export local resolver routes only
where their peering agreements allow it.

The monitoring system keeps a healthy reference, an earlier interval,
and the current incident interval. You can inspect BGP and forwarding
from each router, compare DNS measurements across client groups, trace
recorded queries, and send new DNS queries.

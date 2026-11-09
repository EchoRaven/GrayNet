The catalog frontend and server have established addresses and secondary
addresses. The network readmitted the secondary addresses during an
endpoint update. Clients in a third site also use the catalog service.
Each site has redundant routes through two spines. TCP connections with
different source ports can use different spines.

The service allows at most 5% of requests to miss 350 ms. A violation
must appear in all three measured windows. Operators can compare request
metrics, trace both parts of a TCP handshake, and inspect BGP and kernel
forwarding records. BGP records describe learned routes. Kernel records
show what each router can use to forward packets.

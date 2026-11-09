Three sites host clients and API replicas. Requests cross a routed
network with redundant paths. The API returns a body whose length is
declared in the HTTP response. The service requires the complete body
within four seconds. A window violates the requirement when at least
5% of requests miss it. A service violation requires three such windows.

Operators can inspect request outcomes, packet headers at connection
termination, and the socket calls recorded at the replicas. A successful
socket write records how many bytes the kernel accepted from the process.
The declared HTTP length describes the body alone. Socket writes also
include the HTTP headers.

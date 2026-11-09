Three sites host clients and API replicas. Clients at one site reach
two virtual service addresses through redundant address translators.
Other clients can also contact the replicas directly. API uploads use
HTTP Expect and receive an interim reply before sending the request body.

The service requires a complete HTTP response within 2.7 seconds.
At least 5% of requests must miss in each of three windows for a service
violation. Operators can compare request outcomes and packet headers
at the clients, translators, and replicas.

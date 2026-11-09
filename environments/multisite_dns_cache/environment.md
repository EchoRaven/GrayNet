Three sites run internal DNS resolvers. Two authoritative servers publish
the catalog, search, inventory, and audit records. The resolver that
answers a client may reuse a cached result or ask an authority for a
fresh answer. A client can use its local resolver or another site's
resolver.

A lookup must return the service address within 250 ms. The service
violates its requirement if at least 5% of lookups miss in each of three
windows. Operators can compare client answers with direct queries to both
authorities. The network capture records the queries and replies between
each resolver and the authorities.

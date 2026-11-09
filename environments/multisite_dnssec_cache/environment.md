Three sites run DNS resolvers. Two authorities serve unsigned service
records, and a third authority serves a signed zone. The resolvers
validate signatures for the signed zone. An NSEC record is a signed
statement that no name exists between two names in DNS order. Resolvers
may reuse a validated NSEC record when answering a later query.

The service requires an address within 250 ms for each measured lookup.
At least 5% of lookups must miss in each of three windows for a service
violation. Operators can inspect client replies, direct authority
answers, the publication history, and the captured upstream exchanges
before and after the update.

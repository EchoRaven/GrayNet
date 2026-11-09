Each site has a catalog frontend and a PostgreSQL database. Frontends
send commits to the active writer and normally read from their regional
database. A replica follows a writer by applying its log of committed
changes. PostgreSQL starts a new log history, called a timeline, when a
replica becomes a writer.

The read requirement is to return the latest acknowledged catalog
publication. Each frontend has its own commit latency limit, set 20 ms
above its baseline median. The service violates its requirement if at
least 5% of operations miss their limit in each of three windows.

Operators can compare the request metrics by frontend and operation.
They can also inspect recorded database state, application records,
and database connectivity from each frontend.

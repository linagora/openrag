"""The clock rules that make a row of the usage API final once it is served.

A row is the sum of one minute. It is served only when its minute is closed,
and it must never change afterwards, although several processes (the API
replicas, every indexer worker) add to the same minute until their next flush.
Three rules, all read on the database's clock so that no process clock matters:

* a flush that comes later than :data:`WRITE_GRACE_SECONDS` after a minute ended
  adds to the first minute still open instead: the quantity is kept, with a later
  minute than it earned, and never changes a minute that may have been served;
* a sum whose minute has not begun on the database's clock (the process's clock
  runs ahead) is added to the current minute, so that it is not served later than
  what a process with a right clock recorded at the same time;
* a minute is served :data:`CLOSE_GRACE_SECONDS` after it ended.

The last must exceed the first by more than a flush statement takes to commit
(it is bounded by :data:`FLUSH_TIMEOUT_SECONDS`): that margin is what guarantees
that nothing lands in a minute while, or after, it is being served. A sum then
reaches the API at most ``BUCKET_SECONDS + CLOSE_GRACE_SECONDS`` after the flush
that wrote it, within the two minutes the quota service allows itself.
"""

BUCKET_SECONDS = 60

#: How often a process writes what it added up to the ledger.
FLUSH_INTERVAL_SECONDS = 5.0

#: The longest a flush statement may take, lock waits included.
FLUSH_TIMEOUT_SECONDS = 5.0

#: A flush later than this after a minute ended does not write into it.
WRITE_GRACE_SECONDS = 20.0

#: A minute is served once it ended this long ago.
CLOSE_GRACE_SECONDS = 30.0

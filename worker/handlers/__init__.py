"""One handler per queue. A handler gets a parsed Event and either returns
(done) or raises (SQS retries the message, then moves it to the DLQ).

Handlers must be safe to run twice for the same event: the ledger stops
most duplicates, but not one that arrives while the first is still running.
"""

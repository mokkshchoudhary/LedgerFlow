# Decision 0005: independent statement reconciliation

## Decision

Import each processor statement revision and its source lines into immutable application records. The request validates metadata, permission, and upload size, then stores an idempotent import job. The scheduler claims jobs with expiring leases, fetches simulator data or parses CSV, and inserts the statement and all lines in one transaction. Rejected jobs retain safe row diagnostics and discard their source text. Dry runs validate synchronously and store nothing. Import serialization is scoped to merchant and statement coverage: identical checksums return the existing version, while changed content at an existing revision conflicts. Simulator fetches use its authenticated HTTP API; the application never reads processor tables.

Reconciliation runs are durable database jobs claimed by the existing scheduler with an expiring lease. A worker reads statement lines and clearing postings in separate, set-based queries. Clearing movements come from finalised journal postings and use provider effective time where available, falling back to journal time. The statement end is the explicit cutoff and the run's configurable grace is five minutes by default. Missing movements remain non-material `timing_pending` until the cutoff grace expires; the scheduler creates a new run when it rechecks. Finished runs and matches never change. A run request is idempotent when its fingerprint of compared statement data, ledger data, and grace decision matches the latest run.

Run totals use provider closing balance minus application closing balance. The sum of match differences plus provider opening balance minus application opening balance equals the run difference. Each unmatched total sums the absolute amount of every non-exact line on that side, including the full amount of amount mismatches. Duplicate lines are paired one to one in input order, remain marked `duplicate`, and leave missing sides null. A closing-balance difference is never clean; timing-only differences inside grace are `pending`. Open or investigating material exceptions block payout requests, approval, and dispatch.

Exception notes and assignment are auditable history entries and do not clear the hold. A reviewer can resolve an exception only after a later run than the last run that saw the issue contains an exact match for the same operation reference and kind. This evidence may come from the same statement revision after the ledger catches up. One unresolved exception is retained per merchant, operation reference, and kind; later runs link their matches to it and add history. Reconciliation does not write or modify journals.

## Trade-offs

- Imports and matching are asynchronous jobs; statement insertion and all source lines are atomic and lease recovery is idempotent.
- Run idempotency uses a fingerprint of compared inputs and the grace decision. Rechecks with changed data or a changed grace decision create new immutable runs.
- CSV export escapes dangerous text prefixes with an apostrophe. Amount columns remain numeric, including legitimate negative movements.

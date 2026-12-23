# 0012. Mark published events in batches and index the hot lookups

Status: accepted

## Context

The first 10,000-order run accepted and settled every order, but 6,085 deliveries were still waiting when the
ten-minute drain limit ended. Samples taken during the run showed two causes:

- The relay read and sorted the whole backlog of unpublished events for every batch of 25 (145 ms and a 6 MB sort on
  disk at 8,000 waiting events) and then used one transaction per published event.
- The balance check that PostgreSQL runs at commit reads the postings of one journal. No index supported that, so every
  commit scanned the whole table: 1.36 billion rows over the run.

## Decision

- The relay still waits for a broker confirmation for each message. It marks all confirmed messages of a batch in one
  transaction. One lease token covers the batch.
- Migration 0007 replaces the unpublished-event index with one on `created_at`, which is the order in which the relay
  claims events.
- Migration 0008 adds indexes on `postings(journal_id)` and `postings(account_id, created_at, id)`.

## Consequences

A relay crash can repeat up to 25 messages, where it could repeat one before. Delivery was already at least once and
consumers ignore an event they have completed, so no money effect changes.
`tests/integration/test_milestone_two_relay.py` covers the crash, and the measured effect is in
`docs/evidence/benchmark.md`.

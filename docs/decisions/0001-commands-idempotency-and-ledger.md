# Decision 0001: Commands, idempotency, and ledger

## Context

Payment requests can be retried after a client loses the response. A retry must not create a second capture for the same merchant order. Provider outcomes can arrive more than once or out of order. The application also needs to show balances that can be recomputed from immutable accounting entries.

## Decision

Scope each idempotency key to the merchant, HTTP method, and concrete action path. Store a fingerprint of the validated canonical request and the original response status and body. The same key and same payload replay the original result. Reusing the key with a different payload conflicts. A separate unique constraint on `(merchant_id, order_reference)` prevents a second capture command for the same merchant order, even when the caller chooses another key.

Store amounts as integer pence in `*_minor` fields. Reject booleans and non-integer amounts at the API model boundary. Payment fee calculation uses integer arithmetic and stores the applied `fee_rule` on the payment.

Post one immutable journal per successful operation. A database function writes the journal and positive postings, then finalises it. Deferred constraint triggers require at least two postings and equal debit and credit totals at commit. Foreign keys constrain account, merchant, and currency scope. Triggers prohibit later mutation of final journal rows and postings. The application role has limited grants.

Derive account balances from postings. Do not maintain a separately editable balance as financial truth. The financial domain service calculates availability from the derived payable balance less active reservations under row locks.

## Alternatives rejected

- **Idempotency key alone as the order uniqueness rule.** A caller could submit the same order under a different key. The merchant/order unique constraint closes that path.
- **Global idempotency keys.** They would collide across merchants or actions and make ownership unclear. Merchant, method, and action path provide the needed scope.
- **Fingerprint the raw request bytes.** Equivalent JSON encodings would differ, while ignored or unvalidated fields could affect identity. The service fingerprints the validated canonical body.
- **Floating-point pounds.** Binary floating point can represent decimal currency values imprecisely. Integer pence keeps stored arithmetic exact.
- **Mutable journal rows or manual balance edits.** They obscure the source of a balance and make audit history harder to verify. A verified reversal must be recorded as a linked compensating entry; CSV corrections alone do not change a journal.
- **Balance snapshots as the accounting authority.** Snapshots can drift from the ledger. Balances are derived from postings; a projection would need to remain rebuildable and verifiable.
- **Application-only balancing checks.** A bug or alternate writer could store an unbalanced journal. Database deferred checks enforce equality at commit as well.

## Consequences and limits

- Clients can retry a committed command and receive the original response. The provider operation and eventual journal still converge separately through the stable provider reference and operation uniqueness.
- Idempotency records are retained for the life of the demo. They are not a short-lived cache.
- The database enforces journal structure, ownership scope, immutability, and debit-credit equality. It does not independently prove that a payment was economically valid or that a refund has enough available funds. Those checks run in domain transactions under deterministic locks.
- This ledger has three GBP account codes per merchant: provider clearing, merchant payable, and platform fee revenue. It models a fictional simulator and is not a general accounting package.
- Reconciliation statement corrections do not create compensating journals. Only a verified business reversal would need a linked compensating entry.

export type Actor = { type: "user" | "api_key" | "system"; id: string; name: string };
export type Page<T> = { items: T[]; next_cursor?: string | null };

export type Membership = {
  merchant_id: string;
  merchant_name: string;
  role: string;
  permissions: string[];
  is_demo_run: boolean;
};
export type Session = {
  user: { id: string; username: string };
  session_kind: "standard" | "showcase";
  csrf_token: string;
  memberships: Membership[];
};

export type Overview = {
  period: { from: string; to: string };
  as_of: string;
  flows: {
    gross_captured_minor: number;
    refunded_minor: number;
    fees_minor: number;
    paid_out_minor: number;
    capture_count: number;
    refund_count: number;
    payout_count: number;
  };
  balances: {
    payable_minor: number;
    reserved_minor: number;
    available_minor: number;
    clearing_minor: number;
    revenue_minor: number;
  };
  pending: { operations: number; unknown: number; awaiting_approval: number };
  open_exceptions: { count: number; absolute_minor: number };
  daily: Array<{
    date: string;
    captured_minor: number;
    refunded_minor: number;
    paid_out_minor: number;
  }>;
  next_actions: Array<{
    code: string;
    severity: "info" | "warning" | "critical";
    title: string;
    detail: string;
    count: number;
    href: string;
  }>;
};

export type PaymentSummary = {
  id: string;
  order_reference: string;
  amount_minor: number;
  currency: "GBP";
  fee_minor: number;
  status: string;
  created_at: string;
  operation_id?: string;
  provider_reference?: string;
  refunded_minor: number;
  refundable_minor: number;
};
export type TimelineEntry = {
  id: string;
  at: string;
  type:
    | "command"
    | "publish"
    | "http_attempt"
    | "provider_result"
    | "callback"
    | "redelivery"
    | "state"
    | "journal"
    | "decision"
    | "investigation";
  title: string;
  detail?: string;
  outcome?: "ok" | "waiting" | "failed" | "ignored";
  link?: {
    kind: "payment" | "refund" | "payout" | "journal" | "exception" | "statement";
    id: string;
  };
};
export type Refund = {
  refund_id: string;
  payment_id: string;
  order_reference: string;
  amount_minor: number;
  currency: "GBP";
  status: string;
  created_at: string;
  operation_id?: string;
  provider_reference?: string;
  requested_by: Actor;
  reservation?: { status: string; amount_minor: number; changed_at?: string };
  journal_id?: string;
  failure_code?: string;
  timeline: TimelineEntry[];
};
export type PaymentDetail = PaymentSummary & {
  fee_rule: string;
  journal_id?: string;
  retry_risk_reason?: string;
  refundable: {
    captured_minor: number;
    refunded_minor: number;
    pending_minor: number;
    refundable_minor: number;
    merchant_available_minor: number;
    max_request_minor: number;
    blocked_reason?: string;
  };
  refunds: Refund[];
  effect: {
    http_attempts: number;
    provider_operations: number;
    callbacks_received: number;
    duplicates_ignored: number;
    journals: number;
    explanation: string;
  };
  timeline: TimelineEntry[];
};

export type Balances = {
  currency: "GBP";
  payable_minor: number;
  reserved_minor: number;
  available_minor: number;
  clearing_minor: number;
  revenue_minor: number;
  as_of: string;
  payout_hold: { held: boolean; reason?: string; open_exceptions: number };
};
export type Reservation = { status: string; amount_minor: number; changed_at?: string };
export type Payout = {
  payout_id: string;
  amount_minor: number;
  currency: "GBP";
  status: string;
  created_at: string;
  expires_at?: string;
  operation_id?: string;
  provider_reference?: string;
  requested_by: Actor;
  decided_by?: Actor;
  decided_at?: string;
  decision_reason?: string;
  reservation?: Reservation;
  journal_id?: string;
  failure_code?: string;
  can_decide: boolean;
  decide_blocked_reason?: string;
  timeline: TimelineEntry[];
};

export type Account = {
  id: string;
  code: string;
  account_type: string;
  currency: "GBP";
  debit_minor: number;
  credit_minor: number;
  balance_minor: number;
};
export type Posting = {
  posting_id: string;
  journal_id: string;
  event_reference: string;
  kind: string;
  side: "debit" | "credit";
  amount_minor: number;
  running_balance_minor: number;
  created_at: string;
};
export type JournalSummary = {
  id: string;
  operation_id: string;
  event_reference: string;
  kind: string;
  currency: "GBP";
  total_minor: number;
  created_at: string;
  source: { kind: "payment" | "refund" | "payout"; id: string };
};
export type Journal = JournalSummary & {
  postings: Array<{
    account_id: string;
    account_code: string;
    account_type: string;
    side: "debit" | "credit";
    amount_minor: number;
  }>;
};
export type TrialBalance = {
  as_of: string;
  rows: Array<{
    code: string;
    account_type: string;
    debit_minor: number;
    credit_minor: number;
    balance_minor: number;
  }>;
  total_debit_minor: number;
  total_credit_minor: number;
  balanced: boolean;
  journal_count: number;
  posting_count: number;
};

export type Statement = {
  id: string;
  statement_identifier: string;
  revision: number;
  status: "pending" | "imported" | "rejected";
  source: "simulator" | "csv";
  currency: "GBP";
  opening_balance_minor: number;
  closing_balance_minor: number;
  period_start: string;
  period_end: string;
  checksum: string;
  line_count: number;
  imported_by: Actor;
  created_at: string;
  superseded_by?: string;
  latest_run_id?: string;
};
export type ImportJob = {
  import_id: string;
  status: "queued" | "running" | "imported" | "rejected" | "failed";
  existing: boolean;
  statement_id?: string;
  errors: Array<{ row?: number; code: string; message: string }>;
  created_at: string;
  completed_at?: string;
};
export type StatementLine = {
  row: number;
  line_id: string;
  operation_reference: string;
  kind: string;
  amount_minor: number;
  currency: "GBP";
  effective_at: string;
};
export type StatementPreview = {
  valid: boolean;
  errors: Array<{ row?: number; code: string; message: string }>;
  summary?: {
    line_count: number;
    opening_balance_minor: number;
    closing_balance_minor: number;
    lines_total_minor: number;
  };
};
export type ReconciliationComparison = {
  left: Statement;
  right: Statement;
  rows: Array<{
    operation_reference: string;
    kind: string;
    left_amount_minor?: number;
    right_amount_minor?: number;
    change: "same" | "changed" | "added" | "removed";
  }>;
};
export type ReconciliationCounts = {
  exact: number;
  amount_mismatch: number;
  missing_at_provider: number;
  missing_locally: number;
  duplicate: number;
  timing_pending: number;
  conflicting_identity: number;
};
export type ReconciliationRun = {
  id: string;
  statement_id: string;
  statement_identifier: string;
  statement_revision: number;
  status: "queued" | "running" | "clean" | "pending" | "exceptions" | "failed";
  created_at: string;
  completed_at?: string;
  cutoff_at: string;
  grace_seconds: number;
  counts: ReconciliationCounts;
  provider_closing_minor: number;
  application_closing_minor: number;
  difference_minor: number;
  /** Absolute sum of every non-exact provider line, including mismatches and duplicates. */
  unmatched_provider_minor: number;
  /** Absolute sum of every non-exact application movement, including mismatches and duplicates. */
  unmatched_application_minor: number;
  open_material_exceptions: number;
  superseded: boolean;
};
export type ReconciliationMatch = {
  operation_reference: string;
  kind: string;
  provider_amount_minor?: number;
  application_amount_minor?: number;
  difference_minor: number;
  reason: keyof ReconciliationCounts;
  line_id?: string;
  journal_id?: string;
  exception_id?: string;
};
export type ExceptionHistoryEntry = {
  at: string;
  actor: Actor;
  action: string;
  note?: string;
  run_id?: string;
};
export type ReconciliationException = {
  id: string;
  run_id: string;
  statement_id: string;
  operation_reference: string;
  kind: string;
  reason: keyof ReconciliationCounts;
  material: boolean;
  provider_amount_minor?: number;
  application_amount_minor?: number;
  difference_minor: number;
  status: "open" | "investigating" | "resolved";
  assigned_to?: Actor;
  created_at: string;
  resolved_at?: string;
  resolved_by?: Actor;
  resolution?: { reason: string; evidence_run_id: string };
  evidence_run_id?: string;
  can_resolve: boolean;
  resolve_blocked_reason?: string;
  history: ExceptionHistoryEntry[];
};

export type Activity = {
  as_of: string;
  outbox: { pending: number; oldest_seconds?: number };
  queues: Array<{ name: string; purpose: string; messages?: number; available: boolean }>;
  operations: { processing: number; unknown: number; needs_attention: number };
  items: Array<{
    operation_id: string;
    kind: string;
    status: string;
    provider_reference?: string;
    amount_minor: number;
    age_seconds: number;
    attempts: number;
    next_check_at?: string;
    reason?: string;
    href: string;
  }>;
  invariants: {
    checked_at: string;
    ok: boolean;
    failures: Array<{ code: string; detail: string }>;
  };
};
export type DeadLetter = {
  id: string;
  event_id: string;
  operation_id?: string;
  reason: string;
  attempts: number;
  created_at: string;
  redriven_at?: string;
  redriven_by?: Actor;
  redrive_blocked_reason?: string;
};
export type Member = { user_id: string; username: string; role: string; created_at: string };
export type ApiKey = {
  id: string;
  label: string;
  prefix: string;
  scopes: string[];
  created_at: string;
  created_by?: Actor;
  revoked_at?: string;
  secret?: string;
};
export type AuditRecord = {
  id: string;
  at: string;
  actor: Actor;
  action: string;
  object_type: string;
  object_id: string;
  reason?: string;
  correlation_id: string;
  details: Record<string, unknown>;
};

export type DemoStep = {
  number: 1 | 2 | 3 | 4 | 5 | 6;
  key: "charge" | "retry" | "refund" | "reconcile" | "payout" | "prove";
  title: string;
  why: string;
  status: "locked" | "ready" | "running" | "waiting" | "passed" | "failed";
  checks: Array<{ name: string; expected: string | number; actual: string | number; ok: boolean }>;
  events: Array<{ at: string; title: string; detail?: string }>;
  evidence: Array<{ label: string; href: string }>;
};
export type DemoRun = {
  id: string;
  scenario: string;
  merchant_id: string;
  merchant_name: string;
  created_at: string;
  status: "in_progress" | "passed" | "failed";
  next_action?: {
    step: number;
    label: string;
    detail: string;
    required_role: "operator" | "reviewer";
    can_act: boolean;
    blocked_reason?: string;
  };
  steps: DemoStep[];
};

export type ErrorPayload = {
  error: {
    code: string;
    message: string;
    correlation_id: string;
    details?: Array<{ code?: string; message?: string }>;
  };
};

import { expect, test, type Page, type Route } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import type {
  Activity,
  ApiKey,
  AuditRecord,
  DemoRun,
  DeadLetter,
  ImportJob,
  Member,
  Page as ApiPage,
  ReconciliationComparison,
  ReconciliationException,
  ReconciliationMatch,
  ReconciliationRun,
  Session,
  Statement,
  StatementLine,
  StatementPreview,
} from "../../src/lib/api-types";

const merchantId = "mer_willow";
const paymentId = "pay_wb1042";
const payoutId = "pyo_request_1";
const baseMerchant = `/m/${merchantId}`;

type Call = {
  path: string;
  method: string;
  headers: Record<string, string>;
  body: unknown;
  url: URL;
};
type ApiOptions = {
  session?: Session;
  signedOut?: boolean;
  longReferences?: boolean;
  openExceptions?: number;
  failPaymentList?: boolean;
  intercept?: (route: Route, call: Call, index: number) => Promise<boolean | void>;
  stream?: (route: Route, call: Call, index: number) => Promise<boolean>;
};

function sessionFor(
  role: "operator" | "reviewer" | "viewer" = "operator",
  includeSecondMerchant = false,
): Session {
  const permissions =
    role === "reviewer"
      ? ["read", "payments.create", "refunds.request", "payouts.request", "payouts.decide"]
      : role === "viewer"
        ? ["read"]
        : ["read", "payments.create", "refunds.request", "payouts.request"];
  const session: Session = {
    user: {
      id: role === "reviewer" ? "usr_reviewer" : role === "viewer" ? "usr_viewer" : "usr_operator",
      username: role === "reviewer" ? "reviewer" : role === "viewer" ? "viewer" : "willow-ops",
    },
    session_kind: "standard",
    csrf_token: "csrf-fixture-not-secret",
    memberships: [
      {
        merchant_id: merchantId,
        merchant_name: "Willow Books",
        role,
        permissions,
        is_demo_run: true,
      },
    ],
  };
  if (includeSecondMerchant)
    session.memberships.push({
      merchant_id: "mer_elm",
      merchant_name: "Elm Records",
      role,
      permissions,
      is_demo_run: true,
    });
  return session;
}

const overviewFixture = {
  period: { from: "2026-12-01T00:00:00Z", to: "2026-12-23T00:00:00Z" },
  as_of: "2026-12-22T12:00:00Z",
  flows: {
    gross_captured_minor: 12500,
    refunded_minor: 2500,
    fees_minor: 250,
    paid_out_minor: 9750,
    capture_count: 1,
    refund_count: 1,
    payout_count: 1,
  },
  balances: {
    payable_minor: 0,
    reserved_minor: 0,
    available_minor: 0,
    clearing_minor: 250,
    revenue_minor: 250,
  },
  pending: { operations: 1, unknown: 1, awaiting_approval: 1 },
  open_exceptions: { count: 1, absolute_minor: 100 },
  daily: [
    { date: "2026-12-21", captured_minor: 12500, refunded_minor: 2500, paid_out_minor: 9750 },
  ],
  next_actions: [
    {
      code: "unknown",
      severity: "critical" as const,
      title: "Resolve unknown payment",
      detail: "Provider result is still being checked.",
      count: 1,
      href: "/payments?status=unknown",
    },
  ],
};

function paymentFixture(longReferences = false) {
  const long = "WB-ORDER-" + "X".repeat(115);
  return {
    id: paymentId,
    order_reference: longReferences ? long : "WB-1042",
    amount_minor: 12500,
    currency: "GBP" as const,
    fee_minor: 250,
    status: "unknown",
    created_at: "2026-12-22T09:00:00Z",
    operation_id: `op_${"a".repeat(26)}`,
    provider_reference: longReferences ? `cap_${"b".repeat(80)}` : "cap_wb1042",
    refunded_minor: 0,
    refundable_minor: 12250,
    fee_rule: "2% rounded half up; captured fee snapshot",
    retry_risk_reason:
      "The provider may have accepted the first request even though the response was lost. Reusing the original operation is safe; creating another charge can charge the customer twice.",
    refundable: {
      captured_minor: 12500,
      refunded_minor: 0,
      pending_minor: 0,
      refundable_minor: 12500,
      merchant_available_minor: 12250,
      max_request_minor: 12250,
    },
    refunds: [],
    effect: {
      http_attempts: 2,
      provider_operations: 1,
      callbacks_received: 2,
      duplicates_ignored: 1,
      journals: 1,
      explanation:
        "The response was lost after processor acceptance. A retry reused the original provider reference, and duplicate callbacks converged on the existing operation.",
    },
    timeline: [
      {
        id: "evt_1",
        at: "2026-12-22T09:00:00Z",
        type: "command" as const,
        title: "Payment command accepted",
        detail: "The merchant request was committed.",
      },
      {
        id: "evt_2",
        at: "2026-12-22T09:00:01Z",
        type: "http_attempt" as const,
        title: "Processor response was lost",
        detail: "The processor may have accepted this operation.",
        outcome: "waiting" as const,
      },
      {
        id: "evt_3",
        at: "2026-12-22T09:00:02Z",
        type: "callback" as const,
        title: "Success callback received",
        detail: "The provider reference and amount matched.",
      },
      {
        id: "evt_4",
        at: "2026-12-22T09:00:03Z",
        type: "redelivery" as const,
        title: "Duplicate callback ignored",
        detail: "This logical event was already applied.",
        outcome: "ignored" as const,
      },
      {
        id: "evt_5",
        at: "2026-12-22T09:00:04Z",
        type: "journal" as const,
        title: "Capture journal posted",
        link: { kind: "journal" as const, id: "jrn_capture" },
      },
    ],
  };
}

const balancesFixture = (openExceptions = 0) => ({
  currency: "GBP" as const,
  payable_minor: 12250,
  reserved_minor: 0,
  available_minor: 12250,
  clearing_minor: 12500,
  revenue_minor: 250,
  as_of: "2026-12-22T12:00:00Z",
  payout_hold: {
    held: openExceptions > 0,
    reason: openExceptions
      ? "Resolve the material statement amount mismatch before payout."
      : undefined,
    open_exceptions: openExceptions,
  },
});

function payoutFixture(session: Session): Record<string, unknown> {
  const requesterId = "usr_operator";
  const canDecide =
    session.user.id !== requesterId &&
    session.memberships[0]?.permissions.includes("payouts.decide") === true;
  return {
    payout_id: payoutId,
    amount_minor: 9750,
    currency: "GBP",
    status: "awaiting_approval",
    created_at: "2026-12-22T10:00:00Z",
    expires_at: "2026-12-23T10:00:00Z",
    operation_id: "op_payout_1",
    provider_reference: undefined,
    requested_by: { type: "user", id: requesterId, name: "Willow Operator" },
    reservation: { status: "active", amount_minor: 9750, changed_at: "2026-12-22T10:00:00Z" },
    can_decide: canDecide,
    decide_blocked_reason: canDecide
      ? undefined
      : session.user.id === requesterId
        ? "Two-person rule: the requester cannot decide their own payout."
        : "Your session does not have payouts.decide permission.",
    timeline: [
      {
        id: "evt_payout",
        at: "2026-12-22T10:00:00Z",
        type: "decision",
        title: "Payout requested",
        detail: "Funds were reserved pending review.",
      },
    ],
  };
}

async function json(
  route: Route,
  data: unknown,
  status = 200,
  headers: Record<string, string> = {},
) {
  await route.fulfill({
    status,
    contentType: "application/json",
    headers,
    body: JSON.stringify(data),
  });
}

async function installApi(page: Page, options: ApiOptions = {}) {
  const session = options.session ?? sessionFor();
  const calls: Call[] = [];
  let authReads = 0;
  let eventReads = 0;
  await page.route("**/api/lf/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.slice("/api/lf".length);
    const method = request.method();
    const headers = request.headers();
    let body: unknown;
    try {
      body = request.postDataJSON();
    } catch {
      body = undefined;
    }
    const call: Call = { path, method, headers, body, url };
    calls.push(call);
    if (path.endsWith("/events")) {
      eventReads += 1;
      if (options.stream && (await options.stream(route, call, eventReads))) return;
      await route.abort("failed");
      return;
    }
    if (options.intercept && (await options.intercept(route, call, calls.length)) !== false) return;
    if (path === "/v1/auth/me" && method === "GET") {
      authReads += 1;
      if (options.signedOut && authReads === 1)
        return json(
          route,
          {
            error: {
              code: "not_authenticated",
              message: "Sign in required",
              correlation_id: "cor_signed_out",
            },
          },
          401,
          { "x-correlation-id": "cor_signed_out" },
        );
      return json(route, session);
    }
    if (path === "/v1/auth/login" && method === "POST")
      return json(route, session, 200, {
        "set-cookie": "lf_session=browser-fixture; Path=/; HttpOnly; SameSite=Strict",
      });
    if (path === "/v1/auth/showcase" && method === "POST")
      return json(route, { ...session, session_kind: "showcase" }, 201);
    if (path.endsWith("/overview") && method === "GET") return json(route, overviewFixture);
    if (path.endsWith("/payments") && method === "GET") {
      if (options.failPaymentList)
        return json(
          route,
          {
            error: {
              code: "temporary_failure",
              message: "Payment service is temporarily unavailable",
              correlation_id: "cor_payment_read",
            },
          },
          503,
          { "x-correlation-id": "cor_payment_read" },
        );
      const order = options.longReferences ? "WB-ORDER-" + "X".repeat(115) : "WB-1042";
      const items = [
        {
          id: paymentId,
          order_reference: order,
          amount_minor: 12500,
          currency: "GBP",
          fee_minor: 250,
          status: "unknown",
          created_at: "2026-12-22T09:00:00Z",
          operation_id: `op_${"a".repeat(26)}`,
          provider_reference: options.longReferences ? `cap_${"b".repeat(80)}` : "cap_wb1042",
          refunded_minor: 0,
          refundable_minor: 12250,
        },
      ];
      return json(route, {
        items,
        next_cursor: url.searchParams.get("cursor") ? null : "cursor-next",
      });
    }
    if (path === `/v1/merchants/${merchantId}/payments` && method === "POST")
      return json(
        route,
        {
          payment_id: paymentId,
          operation_id: "op_demo",
          status: "accepted",
          status_url: `${baseMerchant}/payments/${paymentId}`,
        },
        202,
      );
    if (path.endsWith(`/payments/${paymentId}`) && method === "GET")
      return json(route, paymentFixture(options.longReferences));
    if (path.includes(`/payments/${paymentId}/refunds`) && method === "POST")
      return json(route, { refund_id: "rfd_partial", status: "accepted" }, 202);
    if (path.endsWith("/balances") && method === "GET")
      return json(route, balancesFixture(options.openExceptions ?? 0));
    if (path.endsWith("/payouts") && method === "GET")
      return json(route, {
        items: [payoutFixture(session)],
        next_cursor: url.searchParams.get("cursor") ? null : "payout-next",
      });
    if (path === `/v1/merchants/${merchantId}/payouts` && method === "POST")
      return json(route, { ...payoutFixture(session), status: "awaiting_approval" }, 202);
    if (path === `/v1/merchants/${merchantId}/payouts/${payoutId}` && method === "GET")
      return json(route, payoutFixture(session));
    if (path.includes(`/payouts/${payoutId}/approve`) && method === "POST")
      return json(
        route,
        {
          ...payoutFixture(session),
          status: "processing",
          decided_by: { type: "user", id: session.user.id, name: session.user.username },
          decided_at: "2026-12-22T11:00:00Z",
        },
        202,
      );
    if (path.includes(`/payouts/${payoutId}/reject`) && method === "POST")
      return json(
        route,
        {
          ...payoutFixture(session),
          status: "rejected",
          decision_reason: (body as { reason?: string } | undefined)?.reason,
          decided_by: { type: "user", id: session.user.id, name: session.user.username },
        },
        200,
      );
    if (path.endsWith("/accounts") && method === "GET")
      return json(route, {
        as_of: "2026-12-22T12:00:00Z",
        items: [
          {
            id: "acc_clearing",
            code: "processor_clearing",
            account_type: "asset",
            currency: "GBP",
            debit_minor: 12500,
            credit_minor: 12250,
            balance_minor: 250,
          },
          {
            id: "acc_payable",
            code: "merchant_payable",
            account_type: "liability",
            currency: "GBP",
            debit_minor: 12250,
            credit_minor: 12250,
            balance_minor: 0,
          },
          {
            id: "acc_fee",
            code: "platform_fee_revenue",
            account_type: "revenue",
            currency: "GBP",
            debit_minor: 0,
            credit_minor: 250,
            balance_minor: 250,
          },
        ],
      });
    if (path.includes("/accounts/") && path.endsWith("/postings") && method === "GET") {
      const next = url.searchParams.has("cursor");
      return json(route, {
        items: next
          ? [
              {
                posting_id: "pst_refund",
                journal_id: "jrn_refund",
                event_reference: "ref_wb1042",
                kind: "refund",
                side: "credit",
                amount_minor: 2500,
                running_balance_minor: 10000,
                created_at: "2026-12-22T09:05:00Z",
              },
            ]
          : [
              {
                posting_id: "pst_1",
                journal_id: "jrn_capture",
                event_reference: "cap_wb1042",
                kind: "capture",
                side: "debit",
                amount_minor: 12500,
                running_balance_minor: 12500,
                created_at: "2026-12-22T09:00:00Z",
              },
            ],
        next_cursor: next ? null : "posting-next",
      });
    }
    if (path.endsWith("/trial-balance") && method === "GET")
      return json(route, {
        as_of: "2026-12-22T12:00:00Z",
        rows: [
          {
            code: "processor_clearing",
            account_type: "asset",
            debit_minor: 12500,
            credit_minor: 12250,
            balance_minor: 250,
          },
          {
            code: "merchant_payable",
            account_type: "liability",
            debit_minor: 12250,
            credit_minor: 12250,
            balance_minor: 0,
          },
          {
            code: "platform_fee_revenue",
            account_type: "revenue",
            debit_minor: 0,
            credit_minor: 250,
            balance_minor: 250,
          },
        ],
        total_debit_minor: 24750,
        total_credit_minor: 24750,
        balanced: true,
        journal_count: 3,
        posting_count: 7,
      });
    if (path.endsWith("/journals") && method === "GET")
      return json(route, {
        items: [
          {
            id: "jrn_capture",
            operation_id: "op_capture",
            event_reference: "cap_wb1042",
            kind: "capture",
            currency: "GBP",
            total_minor: 12500,
            created_at: "2026-12-22T09:00:00Z",
            source: { kind: "payment", id: paymentId },
          },
          {
            id: "jrn_refund",
            operation_id: "op_refund",
            event_reference: "ref_wb1042",
            kind: "refund",
            currency: "GBP",
            total_minor: 2500,
            created_at: "2026-12-22T09:05:00Z",
            source: { kind: "refund", id: "rfd_partial" },
          },
          {
            id: "jrn_payout",
            operation_id: "op_payout",
            event_reference: "pay_wb1042",
            kind: "payout",
            currency: "GBP",
            total_minor: 9750,
            created_at: "2026-12-22T09:30:00Z",
            source: { kind: "payout", id: payoutId },
          },
        ],
        next_cursor: url.searchParams.has("cursor") ? null : "journal-next",
      });
    if (path.endsWith("/journals/jrn_capture") && method === "GET")
      return json(route, {
        id: "jrn_capture",
        operation_id: "op_capture",
        event_reference: "cap_wb1042",
        kind: "capture",
        currency: "GBP",
        total_minor: 12500,
        created_at: "2026-12-22T09:00:00Z",
        source: { kind: "payment", id: paymentId },
        postings: [
          {
            account_id: "acc_clearing",
            account_code: "processor_clearing",
            account_type: "asset",
            side: "debit",
            amount_minor: 12500,
          },
          {
            account_id: "acc_payable",
            account_code: "merchant_payable",
            account_type: "liability",
            side: "credit",
            amount_minor: 12250,
          },
          {
            account_id: "acc_fee",
            account_code: "platform_fee_revenue",
            account_type: "revenue",
            side: "credit",
            amount_minor: 250,
          },
        ],
      });
    if (path.endsWith("/journals/export"))
      return route.fulfill({
        status: 200,
        contentType: url.searchParams.get("format") === "json" ? "application/json" : "text/csv",
        headers: {
          "content-disposition": `attachment; filename=ledger-${url.searchParams.get("format")}.csv`,
        },
        body:
          url.searchParams.get("format") === "json"
            ? "[]"
            : "event_reference,amount_minor\ncap_wb1042,12500\n",
      });
    if (path === `/v1/merchants/${merchantId}/refunds/rfd_partial` && method === "GET")
      return json(route, {
        refund_id: "rfd_partial",
        payment_id: paymentId,
        order_reference: "WB-1042",
        amount_minor: 2500,
        currency: "GBP",
        status: "succeeded",
        created_at: "2026-12-22T09:05:00Z",
        requested_by: { type: "user", id: "usr_operator", name: "Willow Operator" },
        timeline: [],
      });
    if (path === "/v1/auth/logout" && method === "POST")
      return json(route, { status: "logged_out" });
    return json(
      route,
      {
        error: {
          code: "not_found",
          message: `No fixture for ${method} ${path}`,
          correlation_id: "cor_fixture",
        },
      },
      404,
    );
  });
  return { calls, session };
}

async function openApp(page: Page, path = `${baseMerchant}/overview`, options: ApiOptions = {}) {
  const api = await installApi(page, options);
  await page.goto(path);
  return api;
}

async function waitForHeading(page: Page, name: string | RegExp) {
  await expect(page.getByRole("heading", { level: 1, name })).toBeVisible();
}

/** Checks of the finished page must not run while it still shows its loading state. */
async function waitForData(page: Page) {
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page.getByText(/^Loading/)).toHaveCount(0);
}

const statementOne: Statement = {
  id: "stm_wb1042_r1",
  statement_identifier: "willow-jan",
  revision: 1,
  status: "imported",
  source: "simulator",
  currency: "GBP",
  opening_balance_minor: 0,
  closing_balance_minor: 10100,
  period_start: "2026-01-15T00:00:00Z",
  period_end: "2026-01-16T00:00:00Z",
  checksum: "sha256-aaa",
  line_count: 2,
  imported_by: { type: "user", id: "usr_operator", name: "Willow Operator" },
  created_at: "2026-01-16T00:00:00Z",
  latest_run_id: "run_wb1042_r1",
};
const statementTwo: Statement = {
  ...statementOne,
  id: "stm_wb1042_r2",
  revision: 2,
  closing_balance_minor: 10000,
  checksum: "sha256-bbb",
  latest_run_id: "run_wb1042_r2",
};
const statementLineFixture: StatementLine[] = [
  {
    row: 2,
    line_id: "L1",
    operation_reference: "cap_WB1042",
    kind: "capture",
    amount_minor: 12500,
    currency: "GBP",
    effective_at: "2026-01-15T09:00:00Z",
  },
  {
    row: 3,
    line_id: "L2",
    operation_reference: "ref_WB1042",
    kind: "refund",
    amount_minor: -2400,
    currency: "GBP",
    effective_at: "2026-01-15T09:05:00Z",
  },
];
const statementPreviewFixture: StatementPreview = {
  valid: false,
  errors: [{ row: 4, code: "invalid_amount", message: "Amount must be an integer pence value." }],
  summary: {
    line_count: 2,
    opening_balance_minor: 0,
    closing_balance_minor: 10100,
    lines_total_minor: 10100,
  },
};
const validStatementPreview: StatementPreview = {
  valid: true,
  errors: [],
  summary: {
    line_count: 2,
    opening_balance_minor: 0,
    closing_balance_minor: 10100,
    lines_total_minor: 10100,
  },
};
const comparisonFixture: ReconciliationComparison = {
  left: statementOne,
  right: statementTwo,
  rows: [
    {
      operation_reference: "cap_WB1042",
      kind: "capture",
      left_amount_minor: 12500,
      right_amount_minor: 12500,
      change: "same",
    },
    {
      operation_reference: "ref_WB1042",
      kind: "refund",
      left_amount_minor: -2400,
      right_amount_minor: -2500,
      change: "changed",
    },
  ],
};
const runFixture: ReconciliationRun = {
  id: "run_wb1042_r1",
  statement_id: statementOne.id,
  statement_identifier: statementOne.statement_identifier,
  statement_revision: statementOne.revision,
  status: "exceptions",
  created_at: "2026-01-16T00:05:00Z",
  completed_at: "2026-01-16T00:05:01Z",
  cutoff_at: "2026-01-16T00:00:00Z",
  grace_seconds: 300,
  counts: {
    exact: 1,
    amount_mismatch: 1,
    missing_at_provider: 0,
    missing_locally: 0,
    duplicate: 0,
    timing_pending: 0,
    conflicting_identity: 0,
  },
  provider_closing_minor: 10100,
  application_closing_minor: 10000,
  difference_minor: 100,
  unmatched_provider_minor: 100,
  unmatched_application_minor: 0,
  open_material_exceptions: 1,
  superseded: false,
};
const netZeroRunFixture: ReconciliationRun = {
  ...runFixture,
  id: "run_net_zero",
  status: "exceptions",
  provider_closing_minor: 10000,
  application_closing_minor: 10000,
  difference_minor: 0,
  open_material_exceptions: 1,
};
const cleanRunFixture: ReconciliationRun = {
  ...runFixture,
  id: "run_clean",
  statement_id: statementTwo.id,
  statement_revision: 2,
  status: "clean",
  provider_closing_minor: 10000,
  application_closing_minor: 10000,
  difference_minor: 0,
  unmatched_provider_minor: 0,
  unmatched_application_minor: 0,
  open_material_exceptions: 0,
  counts: {
    exact: 2,
    amount_mismatch: 0,
    missing_at_provider: 0,
    missing_locally: 0,
    duplicate: 0,
    timing_pending: 0,
    conflicting_identity: 0,
  },
};
const pendingRunFixture: ReconciliationRun = {
  ...runFixture,
  id: "run_pending",
  status: "pending",
  counts: { ...runFixture.counts, amount_mismatch: 0, timing_pending: 1 },
};
const exactClosingMismatchFixture: ReconciliationRun = {
  ...cleanRunFixture,
  id: "run_exact_closing_mismatch",
  status: "clean",
  provider_closing_minor: 10100,
  application_closing_minor: 10000,
  difference_minor: 100,
};
const resolvedOriginalRunFixture: ReconciliationRun = {
  ...runFixture,
  id: "run_resolved_original",
  open_material_exceptions: 0,
};
const matchFixture: ReconciliationMatch[] = [
  {
    operation_reference: "cap_WB1042",
    kind: "capture",
    provider_amount_minor: 12500,
    application_amount_minor: 12500,
    difference_minor: 0,
    reason: "exact",
    line_id: "L1",
    journal_id: "jrn_capture",
  },
  {
    operation_reference: "ref_WB1042",
    kind: "refund",
    provider_amount_minor: -2400,
    application_amount_minor: -2500,
    difference_minor: 100,
    reason: "amount_mismatch",
    line_id: "L2",
    journal_id: "jrn_refund",
    exception_id: "exc_wb1042",
  },
];
const exceptionFixture: ReconciliationException = {
  id: "exc_wb1042",
  run_id: runFixture.id,
  statement_id: statementOne.id,
  operation_reference: "ref_WB1042",
  kind: "refund",
  reason: "amount_mismatch",
  material: true,
  provider_amount_minor: -2400,
  application_amount_minor: -2500,
  difference_minor: 100,
  status: "investigating",
  assigned_to: { type: "user", id: "usr_operator", name: "Willow Operator" },
  created_at: "2026-01-16T00:05:00Z",
  evidence_run_id: "run_clean",
  can_resolve: true,
  history: [
    {
      at: "2026-01-16T00:05:00Z",
      actor: { type: "system", id: "sys", name: "System" },
      action: "opened",
      run_id: runFixture.id,
    },
    {
      at: "2026-01-16T00:06:00Z",
      actor: { type: "system", id: "sys", name: "System" },
      action: "found by run",
      run_id: "run_later_mismatch",
    },
  ],
};
const activityFixture: Activity = {
  as_of: "2026-01-16T00:10:00Z",
  outbox: { pending: 2, oldest_seconds: 143 },
  queues: [
    {
      name: "ledgerflow.operations",
      purpose: "Provider operations",
      messages: 4,
      available: false,
    },
    { name: "ledgerflow.callbacks", purpose: "Verified callbacks", messages: 0, available: true },
  ],
  operations: { processing: 1, unknown: 1, needs_attention: 1 },
  items: [
    {
      operation_id: "op_unknown",
      kind: "capture",
      status: "unknown",
      provider_reference: "cap_wb1042",
      amount_minor: 12500,
      age_seconds: 180,
      attempts: 2,
      next_check_at: "2026-01-16T00:12:00Z",
      reason: "Provider response was lost.",
      href: "/payments/pay_wb1042",
    },
  ],
  invariants: { checked_at: "2026-01-16T00:09:00Z", ok: true, failures: [] },
};
const deadLetterFixture: DeadLetter = {
  id: "dlq_1",
  event_id: "evt_poison",
  operation_id: "op_unknown",
  reason: "Schema version is unsupported.",
  attempts: 4,
  created_at: "2026-01-15T23:00:00Z",
};
const demoStepsFixture: DemoRun["steps"] = [
  {
    number: 1,
    key: "charge",
    title: "Charge",
    why: "The simulator commits capture before dropping the response.",
    status: "passed",
    checks: [{ name: "Captures", expected: 1, actual: 1, ok: true }],
    events: [{ at: "2026-01-15T09:00:00Z", title: "Capture accepted" }],
    evidence: [{ label: "Open payment", href: "/payments/pay_wb1042" }],
  },
  {
    number: 2,
    key: "retry",
    title: "Retry",
    why: "The original operation reference is reused.",
    status: "passed",
    checks: [{ name: "Processor operations", expected: 1, actual: 1, ok: true }],
    events: [],
    evidence: [],
  },
  {
    number: 3,
    key: "refund",
    title: "Refund",
    why: "A partial refund reserves available funds.",
    status: "passed",
    checks: [{ name: "Refunded pence", expected: 2500, actual: 2500, ok: true }],
    events: [],
    evidence: [],
  },
  {
    number: 4,
    key: "reconcile",
    title: "Reconcile",
    why: "The corrected statement proves the original discrepancy.",
    status: "failed",
    checks: [{ name: "Refund amount matches", expected: -2500, actual: -2400, ok: false }],
    events: [],
    evidence: [{ label: "Open reconciliation", href: "/reconciliation/runs/run_wb1042_r1" }],
  },
  {
    number: 5,
    key: "payout",
    title: "Pay out",
    why: "Another operator approves the reserved payout.",
    status: "locked",
    checks: [{ name: "Reviewer approval", expected: "approved", actual: "waiting", ok: false }],
    events: [],
    evidence: [],
  },
  {
    number: 6,
    key: "prove",
    title: "Prove",
    why: "The final evidence bundle links the ledger and statement versions.",
    status: "locked",
    checks: [{ name: "Unbalanced journals", expected: 0, actual: "not run", ok: false }],
    events: [],
    evidence: [],
  },
];
const demoRunFixture: DemoRun = {
  id: "demo_run_1",
  scenario: "lost-response",
  merchant_id: "mer_demo_1",
  merchant_name: "Willow Books demo",
  created_at: "2026-01-15T09:00:00Z",
  status: "in_progress",
  next_action: {
    step: 4,
    label: "Investigate statement mismatch",
    detail: "Import the corrected revision, then link it as evidence.",
    required_role: "reviewer",
    can_act: false,
    blocked_reason: "Only the reviewer can take this action.",
  },
  steps: demoStepsFixture,
};
const memberFixture: Member = {
  user_id: "usr_owner",
  username: "willow-owner",
  role: "owner",
  created_at: "2026-01-01T00:00:00Z",
};
const apiKeyFixture: ApiKey = {
  id: "key_1",
  label: "warehouse",
  prefix: "lfk_demo",
  scopes: ["read"],
  created_at: "2026-01-01T00:00:00Z",
  created_by: { type: "user", id: "usr_owner", name: "willow-owner" },
};
const auditFixture: AuditRecord = {
  id: "aud_1",
  at: "2026-01-16T00:00:00Z",
  actor: { type: "user", id: "usr_owner", name: "willow-owner" },
  action: "member.added",
  object_type: "member",
  object_id: "usr_new",
  reason: "On-call access",
  correlation_id: "cor_audit",
  details: { role: "operator" },
};

function opsSession(
  role: "owner" | "operator" | "reviewer" | "viewer" = "operator",
  showcase = false,
): Session {
  const full = [
    "read",
    "payments.create",
    "refunds.request",
    "payouts.request",
    "payouts.decide",
    "statements.import",
    "exceptions.investigate",
    "exceptions.resolve",
    "deadletters.redrive",
    "members.manage",
    "keys.manage",
    "demo.run",
  ];
  const permissions =
    role === "owner"
      ? full
      : role === "reviewer"
        ? ["read", "exceptions.resolve", "members.manage", "demo.run"]
        : role === "operator"
          ? [
              "read",
              "statements.import",
              "exceptions.investigate",
              "deadletters.redrive",
              "demo.run",
            ]
          : ["read"];
  return {
    user: { id: role === "owner" ? "usr_owner" : `usr_${role}`, username: `willow-${role}` },
    session_kind: showcase ? "showcase" : "standard",
    csrf_token: "csrf-fixture-not-secret",
    memberships: [
      {
        merchant_id: merchantId,
        merchant_name: "Willow Books",
        role,
        permissions: showcase ? full : permissions,
        is_demo_run: false,
      },
    ],
  };
}

type OpsOptions = {
  session?: Session;
  demoDisabled?: boolean;
  conflictImport?: boolean;
  importOutcome?: "imported" | "rejected" | "failed";
  existingImport?: boolean;
  existingRun?: boolean;
  preview?: StatementPreview;
  demoRun?: DemoRun;
  closedSession?: boolean;
  stream?: ApiOptions["stream"];
};

async function openOps(page: Page, path: string, options: OpsOptions = {}) {
  let currentException = exceptionFixture;
  let currentDeadLetter = deadLetterFixture;
  const currentDemo = options.demoRun ?? demoRunFixture;
  let importSubmissions = 0;
  const users: Member[] = [
    memberFixture,
    {
      user_id: "usr_operator",
      username: "willow-operator",
      role: "operator",
      created_at: "2026-01-02T00:00:00Z",
    },
  ];
  const keys: ApiKey[] = [apiKeyFixture];
  const custom: ApiOptions["intercept"] = async (route, call, index) => {
    const { path: routePath, method, url, body } = call;
    void index;
    if (options.demoDisabled && routePath === "/v1/demo/runs" && method === "GET")
      return json(
        route,
        {
          error: {
            code: "not_found",
            message: "Demo is disabled",
            correlation_id: "cor_demo_disabled",
          },
        },
        404,
      );
    if (routePath.endsWith("/balances") && method === "GET") return json(route, balancesFixture(1));
    if (routePath.endsWith("/statements/import") && method === "POST") {
      const sent = (body as { revision?: unknown }).revision;
      if (sent !== undefined && !Number.isInteger(sent))
        return json(
          route,
          {
            error: {
              code: "validation_error",
              message: "Request validation failed.",
              correlation_id: "cor_revision",
            },
          },
          422,
        );
      if (url.searchParams.get("dry_run") === "true")
        return json(route, options.preview ?? statementPreviewFixture);
      importSubmissions += 1;
      return json(
        route,
        {
          import_id: "imp_new",
          status: "queued",
          existing: options.existingImport ?? false,
          errors: [],
          created_at: "2026-01-16T00:00:00Z",
        } satisfies ImportJob,
        202,
      );
    }
    if (routePath.endsWith("/statement-imports/imp_new") && method === "GET") {
      const outcome = options.conflictImport ? "rejected" : (options.importOutcome ?? "imported");
      const status = outcome === "failed" && importSubmissions > 1 ? "imported" : outcome;
      return json(route, {
        import_id: "imp_new",
        status,
        existing: options.existingImport ?? false,
        ...(status === "imported" ? { statement_id: "stm_new" } : {}),
        errors:
          status === "rejected"
            ? [
                {
                  row: 4,
                  code: options.conflictImport ? "statement_revision_conflict" : "invalid_amount",
                  message: options.conflictImport
                    ? "Changed content already uses this statement revision."
                    : "Amount is invalid.",
                },
              ]
            : [],
        created_at: "2026-01-16T00:00:00Z",
        completed_at: "2026-01-16T00:00:01Z",
      } satisfies ImportJob);
    }
    if (routePath.endsWith("/statements/compare") && method === "GET")
      return json(route, comparisonFixture);
    if (routePath.endsWith("/export") && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: url.searchParams.get("format") === "json" ? "application/json" : "text/csv",
        headers: { "content-disposition": "attachment; filename=reconciliation-run.csv" },
        body: "run_id,statement_id\nrun_wb1042_r1,stm_wb1042_r1\n",
      });
      return true;
    }
    if (routePath.endsWith("/statements") && method === "GET")
      return json(route, {
        items: [statementOne, statementTwo],
        next_cursor: url.searchParams.has("cursor") ? null : "statement-next",
      } satisfies ApiPage<Statement>);
    if (routePath.endsWith("/statements/stm_new") && method === "GET")
      return json(route, {
        ...statementOne,
        id: "stm_new",
        revision: 3,
      } satisfies Statement);
    if (
      routePath.endsWith("/statements/stm_new/lines") ||
      routePath.endsWith("/statements/stm_wb1042_r1/lines")
    )
      return json(route, {
        items: statementLineFixture,
        next_cursor: null,
      } satisfies ApiPage<StatementLine>);
    if (/\/statements\/[^/]+$/.test(routePath) && method === "GET")
      return json(route, routePath.endsWith("stm_wb1042_r2") ? statementTwo : statementOne);
    if (routePath.endsWith("/reconciliation-runs") && method === "POST")
      return json(
        route,
        {
          run_id: "run_wb1042_r1",
          status: options.existingRun ? "clean" : "queued",
          existing: options.existingRun ?? false,
        },
        202,
      );
    if (routePath.endsWith("/reconciliation-runs") && method === "GET")
      return json(route, {
        items: [cleanRunFixture, runFixture],
        next_cursor: null,
      } satisfies ApiPage<ReconciliationRun>);
    if (routePath.endsWith("/matches") && method === "GET")
      return json(route, {
        items: matchFixture.filter(
          (item) =>
            !url.searchParams.get("reason") || item.reason === url.searchParams.get("reason"),
        ),
        next_cursor: null,
      } satisfies ApiPage<ReconciliationMatch>);
    if (routePath.endsWith("/reconciliation-runs/run_net_zero"))
      return json(route, netZeroRunFixture);
    if (routePath.endsWith("/reconciliation-runs/run_pending"))
      return json(route, pendingRunFixture);
    if (routePath.endsWith("/reconciliation-runs/run_exact_closing_mismatch"))
      return json(route, exactClosingMismatchFixture);
    if (routePath.endsWith("/reconciliation-runs/run_resolved_original"))
      return json(route, resolvedOriginalRunFixture);
    if (routePath.endsWith("/reconciliation-runs/run_clean")) return json(route, cleanRunFixture);
    if (/\/reconciliation-runs\/[^/]+$/.test(routePath)) return json(route, runFixture);
    if (routePath.endsWith("/exceptions") && method === "GET")
      return json(route, {
        items: [currentException],
        next_cursor: null,
      } satisfies ApiPage<ReconciliationException>);
    if (routePath.endsWith("/exceptions/exc_wb1042") && method === "GET")
      return json(route, currentException);
    if (routePath.endsWith("/exceptions/exc_wb1042/assign") && method === "POST") {
      currentException = {
        ...currentException,
        assigned_to: {
          type: "user",
          id: String((body as { user_id: string }).user_id),
          name: "willow-owner",
        },
        history: [
          ...currentException.history,
          {
            at: "2026-01-16T00:10:00Z",
            actor: { type: "user", id: "usr_operator", name: "willow-operator" },
            action: "assigned",
          },
        ],
      };
      return json(route, { status: "assigned" });
    }
    if (routePath.endsWith("/exceptions/exc_wb1042/notes") && method === "POST") {
      currentException = {
        ...currentException,
        history: [
          ...currentException.history,
          {
            at: "2026-01-16T00:11:00Z",
            actor: { type: "user", id: "usr_operator", name: "willow-operator" },
            action: "note",
            note: (body as { text: string }).text,
          },
        ],
      };
      return json(route, { status: "noted" });
    }
    if (routePath.endsWith("/exceptions/exc_wb1042/resolve") && method === "POST") {
      const resolution = body as { reason: string; evidence_run_id: string };
      currentException = {
        ...currentException,
        status: "resolved",
        can_resolve: false,
        evidence_run_id: resolution.evidence_run_id,
        resolved_by: { type: "user", id: "usr_reviewer", name: "willow-reviewer" },
        resolved_at: "2026-01-16T00:12:00Z",
        resolution,
        history: [
          ...currentException.history,
          {
            at: "2026-01-16T00:12:00Z",
            actor: { type: "user", id: "usr_reviewer", name: "willow-reviewer" },
            action: "resolved",
            note: resolution.reason,
          },
        ],
      };
      return json(route, { status: "resolved" });
    }
    if (routePath.endsWith("/members") && method === "GET")
      return json(route, { items: users, next_cursor: null } satisfies ApiPage<Member>);
    if (routePath.endsWith("/members") && method === "POST") {
      const submitted = body as { username: string; role: string };
      return json(
        route,
        {
          user_id: "usr_new",
          username: submitted.username,
          role: submitted.role,
          created_at: "2026-01-16T00:00:00Z",
          initial_password: "one-time-password",
        },
        201,
      );
    }
    if (routePath.endsWith("/members/usr_owner") && method === "PATCH")
      return json(route, { ...memberFixture, role: (body as { role: string }).role });
    if (routePath.endsWith("/api-keys") && method === "GET")
      return json(route, { items: keys, next_cursor: null } satisfies ApiPage<ApiKey>);
    if (routePath.endsWith("/api-keys") && method === "POST") {
      const submitted = body as { label: string; scopes: string[] };
      return json(
        route,
        {
          id: "key_new",
          label: submitted.label,
          prefix: "lfk_once",
          scopes: submitted.scopes,
          created_at: "2026-01-16T00:00:00Z",
          secret: "lfk_one-time-secret",
        },
        201,
      );
    }
    if (routePath.endsWith("/api-keys/key_1/rotate") && method === "POST")
      return json(route, { ...apiKeyFixture, secret: "lfk_rotated-secret" }, 201);
    if (routePath.endsWith("/api-keys/key_1/revoke") && method === "POST")
      return json(route, { status: "revoked" });
    if (routePath.endsWith("/audit") && method === "GET")
      return json(route, {
        items: [auditFixture],
        next_cursor: url.searchParams.has("cursor") ? null : "audit-next",
      } satisfies ApiPage<AuditRecord>);
    if (routePath.endsWith("/activity") && method === "GET") return json(route, activityFixture);
    if (routePath.endsWith("/dead-letters") && method === "GET")
      return json(route, {
        items: [currentDeadLetter],
        next_cursor: url.searchParams.has("cursor") ? null : "dead-next",
      } satisfies ApiPage<DeadLetter>);
    if (routePath.endsWith("/dead-letters/dlq_1/redrive") && method === "POST") {
      currentDeadLetter = {
        ...currentDeadLetter,
        redriven_at: "2026-01-16T00:12:00Z",
        redriven_by: { type: "user", id: "usr_operator", name: "willow-operator" },
      };
      return json(route, { status: "redriven" }, 202);
    }
    if (routePath === "/v1/demo/runs" && method === "GET")
      return json(route, {
        items: [currentDemo, { ...currentDemo, id: "demo_run_older", status: "passed" }],
        next_cursor: null,
      } satisfies ApiPage<DemoRun>);
    if (routePath === "/v1/demo/runs" && method === "POST")
      return json(route, { ...currentDemo, id: "demo_run_new" }, 201);
    if (routePath.endsWith("/evidence") && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "content-disposition": "attachment; filename=ledgerflow-evidence.json" },
        body: JSON.stringify({ run_id: "demo_run_1" }),
      });
      return true;
    }
    if (/\/v1\/demo\/runs\/[^/]+\/advance$/.test(routePath) && method === "POST") {
      if (
        currentDemo.next_action?.required_role === "reviewer" &&
        call.headers["x-acting-role"] !== "reviewer"
      )
        return json(
          route,
          {
            error: {
              code: "wrong_role",
              message: "A different reviewer must act.",
              correlation_id: "cor_wrong_role",
            },
          },
          403,
        );
      return json(route, currentDemo);
    }
    if (/\/v1\/demo\/runs\/[^/]+$/.test(routePath) && method === "GET") {
      const id = routePath.split("/").at(-1);
      return json(route, { ...currentDemo, id });
    }
    return false;
  };
  const api = await installApi(page, {
    session: options.session ?? opsSession(),
    stream: options.stream,
    intercept: custom,
  });
  await page.goto(path);
  return api;
}

test("sign in posts without a csrf token and lands on overview", async ({ page }) => {
  const { calls } = await installApi(page);
  await page.goto("/login");
  await page.getByLabel("Username").fill("willow-ops");
  await page.getByLabel("Password").fill("local-only-password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/m\/mer_willow\/overview(?:\?.*)?$/);
  await waitForHeading(page, "Overview");
  const login = calls.find((call) => call.path === "/v1/auth/login");
  expect(login?.headers["x-csrf-token"]).toBeUndefined();
});

test("signed-out visitor is sent to sign in and returned to the page", async ({ page }) => {
  const { calls } = await installApi(page, { signedOut: true });
  await page.goto(`${baseMerchant}/payments`);
  await expect(page).toHaveURL(/\/login\?reason=signed-out/);
  await page.getByLabel("Username").fill("willow-ops");
  await page.getByLabel("Password").fill("local-only-password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(new RegExp(`${baseMerchant}/payments$`));
  await waitForHeading(page, "Payments");
  expect(calls.filter((call) => call.path === "/v1/auth/me").length).toBeGreaterThanOrEqual(2);
});

test("expired session during use returns to sign in with a notice", async ({ page }) => {
  await installApi(page, {
    intercept: async (route, call) => {
      if (call.path.endsWith("/payments") && call.method === "GET") {
        await json(
          route,
          { error: { code: "expired", message: "Session expired", correlation_id: "cor_expired" } },
          401,
        );
        return true;
      }
      return false;
    },
  });
  await page.goto(`${baseMerchant}/payments`);
  await expect(page).toHaveURL(/\/login\?reason=expired/);
  await expect(page.getByRole("status")).toContainText("session expired");
});

test("merchant selector changes every request and survives reload", async ({ page }) => {
  const { calls } = await openApp(page, `${baseMerchant}/overview`, {
    session: sessionFor("operator", true),
  });
  await waitForHeading(page, "Overview");
  await page.getByLabel("Merchant").selectOption("mer_elm");
  await expect(page).toHaveURL(/\/m\/mer_elm\/overview(?:\?.*)?$/);
  await expect.poll(() => calls.some((call) => call.path.includes("/mer_elm/overview"))).toBe(true);
  await page.goto("/");
  await expect(page).toHaveURL(/\/m\/mer_elm\/overview(?:\?.*)?$/);
  await expect(page.getByLabel("Merchant")).toHaveValue("mer_elm");
});

test("user without a merchant sees an explanation", async ({ page }) => {
  await openApp(page, "/", { session: { ...sessionFor(), memberships: [] } });
  await expect(page.getByRole("heading", { name: "No merchant assigned" })).toBeVisible();
  await expect(page.getByText(/no merchant membership/)).toBeVisible();
});

test("overview separates period flows from balances and links to records", async ({ page }) => {
  await openApp(page);
  await waitForHeading(page, "Overview");
  await expect(page.getByRole("heading", { name: "Next actions" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Point-in-time balances" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Period flows" })).toBeVisible();
  await expect(page.getByRole("link", { name: /Gross captured/ })).toHaveAttribute(
    "href",
    /\/payments\?/,
  );
  await expect(page.getByRole("link", { name: /Processor clearing/ })).toHaveAttribute(
    "href",
    /\/ledger$/,
  );
});

test("overview interval is kept in the address", async ({ page }) => {
  await openApp(page);
  await waitForHeading(page, "Overview");
  await expect.poll(() => new URL(page.url()).searchParams.has("from")).toBe(true);
  await expect.poll(() => new URL(page.url()).searchParams.has("to")).toBe(true);
  await page.getByLabel("From (UTC)").fill("2026-12-10");
  await page.getByLabel("To (UTC, exclusive)").fill("2026-12-20");
  await page.getByRole("button", { name: "Apply interval" }).click();
  await expect
    .poll(() => new URL(page.url()).searchParams.get("from"))
    .toBe("2026-12-10T00:00:00Z");
});

test("payments search is debounced and kept in the address", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments`);
  await waitForHeading(page, "Payments");
  await page.getByLabel("Search order, operation or provider reference").fill("WB-10");
  await expect
    .poll(() => new URL(page.url()).searchParams.get("q"), { timeout: 2000 })
    .toBe("WB-10");
});

test("payments filters combine and next page keeps them", async ({ page }) => {
  const { calls } = await openApp(
    page,
    `${baseMerchant}/payments?q=WB&status=unknown&from=2026-12-01T00%3A00%3A00Z&to=2026-12-23T00%3A00%3A00Z`,
  );
  await waitForHeading(page, "Payments");
  await page.getByRole("button", { name: "Next page" }).click();
  await expect
    .poll(() =>
      calls.some(
        (call) =>
          call.path.endsWith("/payments") && call.url.searchParams.get("cursor") === "cursor-next",
      ),
    )
    .toBe(true);
  const next = calls.find(
    (call) =>
      call.path.endsWith("/payments") && call.url.searchParams.get("cursor") === "cursor-next",
  );
  expect(next?.url.searchParams.get("q")).toBe("WB");
  expect(next?.url.searchParams.get("status")).toBe("unknown");
  expect(next?.url.searchParams.get("from")).toContain("2026-12-01");
  expect(next?.url.searchParams.get("to")).toContain("2026-12-23");
});

test("double click on submit sends one payment", async ({ page }) => {
  const { calls } = await openApp(page, `${baseMerchant}/payments`);
  await page.getByLabel("Order reference").fill("WB-1043");
  await page.getByLabel("Amount (GBP)").fill("25.00");
  await page.getByRole("button", { name: "Review payment" }).click();
  const confirm = page.getByRole("button", { name: "Confirm and submit" });
  await expect(confirm).toBeVisible();
  await confirm.evaluate((button) => {
    button.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    button.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
  await expect(page.locator(".action-feedback[role='status']")).toContainText("HTTP 202");
  expect(
    calls.filter(
      (call) => call.path === `/v1/merchants/${merchantId}/payments` && call.method === "POST",
    ),
  ).toHaveLength(1);
});

test("retry after a lost response reuses the idempotency key", async ({ page }) => {
  const keys: string[] = [];
  let postCount = 0;
  await openApp(page, `${baseMerchant}/payments`, {
    intercept: async (route, call) => {
      if (call.path === `/v1/merchants/${merchantId}/payments` && call.method === "POST") {
        keys.push(call.headers["idempotency-key"] ?? "");
        postCount += 1;
        if (postCount === 1) {
          await route.abort("failed");
          return true;
        }
        await json(
          route,
          {
            payment_id: paymentId,
            operation_id: "op_demo",
            status: "accepted",
            status_url: `${baseMerchant}/payments/${paymentId}`,
          },
          202,
        );
        return true;
      }
      return false;
    },
  });
  await page.getByLabel("Order reference").fill("WB-1042");
  await page.getByLabel("Amount (GBP)").fill("125.00");
  await page.getByRole("button", { name: "Review payment" }).click();
  await page.getByRole("button", { name: "Confirm and submit" }).click();
  await expect(page.locator(".action-feedback[role='alert']")).toContainText("API is unavailable");
  await page.getByRole("button", { name: "Review payment" }).click();
  await page.getByRole("button", { name: "Confirm and submit" }).click();
  await expect(page.locator(".action-feedback[role='status']")).toContainText("HTTP 202");
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBeTruthy();
  expect(keys[0]).toBe(keys[1]);
});

test("editing the form after a failure uses a new idempotency key", async ({ page }) => {
  const keys: string[] = [];
  await openApp(page, `${baseMerchant}/payments`, {
    intercept: async (route, call) => {
      if (call.path === `/v1/merchants/${merchantId}/payments` && call.method === "POST") {
        keys.push(call.headers["idempotency-key"] ?? "");
        if (keys.length === 1) {
          await json(
            route,
            {
              error: {
                code: "temporary",
                message: "Try the unchanged request again",
                correlation_id: "cor_retry",
              },
            },
            503,
          );
          return true;
        }
        await json(
          route,
          {
            payment_id: paymentId,
            operation_id: "op_demo",
            status: "accepted",
            status_url: `${baseMerchant}/payments/${paymentId}`,
          },
          202,
        );
        return true;
      }
      return false;
    },
  });
  await page.getByLabel("Order reference").fill("WB-1042");
  await page.getByLabel("Amount (GBP)").fill("125.00");
  await page.getByRole("button", { name: "Review payment" }).click();
  await page.getByRole("button", { name: "Confirm and submit" }).click();
  await expect(page.locator(".action-feedback[role='alert']")).toContainText(
    "Try the unchanged request again",
  );
  await page.getByLabel("Amount (GBP)").fill("126.00");
  await page.getByRole("button", { name: "Review payment" }).click();
  await page.getByRole("button", { name: "Confirm and submit" }).click();
  await expect(page.locator(".action-feedback[role='status']")).toContainText("HTTP 202");
  expect(keys).toHaveLength(2);
  expect(keys[0]).not.toBe(keys[1]);
});

test("unknown payment explains why charging again is risky", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments/${paymentId}`);
  await expect(page.getByText(/Do not submit another charge/)).toBeVisible();
  await expect(page.getByText(/can charge the customer twice/)).toBeVisible();
});

test("payment timeline explains several attempts and one effect", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments/${paymentId}`);
  await waitForHeading(page, /Payment WB-1042/);
  await expect(page.getByText(/2 HTTP attempts/)).toBeVisible();
  await expect(page.getByText(/1 operation/)).toBeVisible();
  await expect(page.getByRole("heading", { name: "Payment timeline" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Processor response was lost" })).toBeVisible();
});

test("refund preview shows remaining capacity and blocks too much", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments/${paymentId}`);
  await page.getByLabel("Partial refund amount (GBP)").fill("200.00");
  await expect(page.getByText(/amount exceeds the payment capacity/i)).toBeVisible();
  await expect(page.getByRole("button", { name: "Review refund" })).toBeDisabled();
  await expect(page.getByText("Merchant available after reservation is consumed:")).toBeVisible();
});

test("refund button explains why it is unavailable", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments/${paymentId}`, { session: sessionFor("viewer") });
  const refund = page.getByRole("button", { name: "Review refund" });
  await expect(refund).toBeDisabled();
  await expect(
    page.getByText("Your session does not have permission to request refunds."),
  ).toBeVisible();
});

test("ledger trial balance shows equal totals and flags inequality", async ({ page }) => {
  await openApp(page, `${baseMerchant}/ledger`);
  await expect(page.getByText(/Balanced: debit total/)).toBeVisible();
  await expect(page.locator(".balance-check")).toContainText(
    "debit total £247.50, credit total £247.50",
  );
  const unbalancedPage = await page.context().newPage();
  await installApi(unbalancedPage, {
    intercept: async (route, call) => {
      if (call.path.endsWith("/trial-balance")) {
        await json(route, {
          as_of: "2026-12-22T12:00:00Z",
          rows: [],
          total_debit_minor: 24750,
          total_credit_minor: 24749,
          balanced: false,
          journal_count: 3,
          posting_count: 7,
        });
        return true;
      }
      return false;
    },
  });
  await unbalancedPage.goto(`${baseMerchant}/ledger`);
  await expect(unbalancedPage.locator(".balance-check")).toContainText("Unbalanced");
  await unbalancedPage.close();
});

test("account postings keep a running balance across pages", async ({ page }) => {
  const { calls } = await openApp(page, `${baseMerchant}/ledger?account=acc_clearing`);
  await page.getByRole("heading", { name: "Account postings" }).waitFor();
  await expect(page.getByText("Running balance", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Next page" }).first().click();
  await expect
    .poll(() =>
      calls.some(
        (call) =>
          call.path.endsWith("/postings") && call.url.searchParams.get("cursor") === "posting-next",
      ),
    )
    .toBe(true);
  await expect(page.getByText("£100.00")).toBeVisible();
  await page.getByRole("button", { name: "Previous page" }).first().click();
  await expect(
    page
      .getByRole("region", { name: "Selected account postings, oldest first" })
      .getByText("£125.00", { exact: true }),
  ).toBeVisible();
  await expect.poll(() => new URL(page.url()).searchParams.has("account_cursor")).toBe(false);
});

test("journal links to its payment refund or payout", async ({ page }) => {
  await openApp(page, `${baseMerchant}/ledger`);
  await expect(page.getByRole("link", { name: "Open payment" })).toHaveAttribute(
    "href",
    new RegExp(`/payments/${paymentId}$`),
  );
  await expect(page.getByRole("link", { name: "Open refund" })).toHaveAttribute(
    "href",
    /\/refunds\/rfd_partial$/,
  );
  await expect(page.getByRole("link", { name: "Open payout" })).toHaveAttribute(
    "href",
    new RegExp(`/payouts/${payoutId}$`),
  );
});

test("ledger export downloads the selected range", async ({ page }) => {
  const { calls } = await openApp(
    page,
    `${baseMerchant}/ledger?from=2026-12-01T00%3A00%3A00Z&to=2026-12-23T00%3A00%3A00Z`,
  );
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("link", { name: "CSV" }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toContain("ledger-csv");
  expect(
    calls.some(
      (call) =>
        call.path.endsWith("/journals/export") &&
        call.url.searchParams.get("from")?.includes("2026-12-01"),
    ),
  ).toBe(true);
});

test("payout request previews the hold", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payouts`);
  await page.getByLabel("Payout amount (GBP)").fill("50.00");
  await expect(page.getByText("Available after hold:").locator("..")).toContainText("£72.50");
  await page.getByRole("button", { name: "Review payout request" }).click();
  await expect(page.getByRole("dialog")).toContainText(
    "A different authorised user must approve or reject this request.",
  );
});

test("requester cannot approve and sees the reason", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payouts/${payoutId}`);
  await expect(page.getByText(/Two-person approval/)).toBeVisible();
  await expect(page.getByText(/different authorised reviewer/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Review approval" })).toBeDisabled();
});

test("reviewer approves after a confirmation summary", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payouts/${payoutId}`, { session: sessionFor("reviewer") });
  await page.getByRole("button", { name: "Review approval" }).click();
  await expect(page.getByRole("dialog")).toContainText(
    "Approve and dispatch the simulated provider payout",
  );
  await page.getByRole("button", { name: "Confirm approval" }).click();
  await expect(page.locator(".action-feedback[role='status']")).toContainText("HTTP 202");
});

test("reject needs a reason", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payouts/${payoutId}`, { session: sessionFor("reviewer") });
  await page.getByRole("button", { name: "Review rejection" }).click();
  await expect(page.getByRole("button", { name: "Confirm rejection" })).toBeDisabled();
  await page.getByLabel("Reason for rejection").fill("Evidence does not support this payout.");
  await expect(page.getByRole("button", { name: "Confirm rejection" })).toBeEnabled();
});

test("payout hold explains the open exceptions", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payouts`, { openExceptions: 1 });
  await expect(page.getByText(/New payouts are blocked/)).toBeVisible();
  await expect(page.locator(".hold-notice")).toContainText("statement amount mismatch");
  await expect(page.getByRole("button", { name: "Review payout request" })).toBeDisabled();
});

test("viewer sees no mutation controls", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments`, { session: sessionFor("viewer") });
  await expect(page.getByRole("button", { name: "Review payment" })).toBeDisabled();
  await page.goto(`${baseMerchant}/payouts`);
  await expect(page.getByRole("button", { name: "Review payout request" })).toBeDisabled();
});

test("stream loss shows polling and recovers", async ({ page }) => {
  let events = 0;
  const { calls } = await openApp(page, `${baseMerchant}/overview`, {
    stream: async (route) => {
      events += 1;
      if (events === 1) {
        await route.abort("failed");
        return true;
      }
      await route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        headers: { "cache-control": "no-cache" },
        body: 'id: evt_live\nevent: change\ndata: {"type":"payment.updated","object_type":"payment","object_id":"pay_wb1042","at":"2026-12-22T12:00:00Z"}\n\n',
      });
      return true;
    },
  });
  await expect(page.locator(".live-state")).toHaveText("Polling");
  await expect
    .poll(() => calls.filter((call) => call.path.endsWith("/events")).length, { timeout: 10_000 })
    .toBeGreaterThan(1);
  await expect
    .poll(() => calls.filter((call) => call.path.endsWith("/overview")).length, { timeout: 3000 })
    .toBeGreaterThan(1);
  await expect(page.locator(".live-state")).toHaveText("Polling");
});

test("long references do not break the layout", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments`, { longReferences: true });
  await expect(page.getByText(/WB-ORDER/)).toBeVisible();
  const metrics = await page.evaluate(() => ({
    width: document.documentElement.clientWidth,
    scroll: document.documentElement.scrollWidth,
  }));
  expect(metrics.scroll).toBeLessThanOrEqual(metrics.width);
});

test("narrow screen has no sideways page scroll", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  for (const path of [
    `${baseMerchant}/overview`,
    `${baseMerchant}/payments`,
    `${baseMerchant}/payments/${paymentId}`,
    `${baseMerchant}/ledger`,
    `${baseMerchant}/payouts`,
  ]) {
    await openApp(page, path);
    await waitForData(page);
    const metrics = await page.evaluate(() => ({
      width: document.documentElement.clientWidth,
      scroll: document.documentElement.scrollWidth,
    }));
    expect(metrics.scroll, path).toBeLessThanOrEqual(metrics.width);
  }
});

test("keyboard alone can request a refund", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments/${paymentId}`);
  await page.getByLabel("Partial refund amount (GBP)").fill("25.00");
  const review = page.getByRole("button", { name: "Review refund" });
  await review.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page.locator(".action-feedback[role='status']")).toContainText("HTTP 202");
  await expect(review).toBeFocused();
});

test("pages have no serious accessibility violations", async ({ page }) => {
  const routes = [
    `${baseMerchant}/overview`,
    `${baseMerchant}/payments`,
    `${baseMerchant}/payments/${paymentId}`,
    `${baseMerchant}/ledger`,
    `${baseMerchant}/payouts`,
  ];
  for (const path of routes) {
    await openApp(page, path);
    await waitForData(page);
    const results = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
      .analyze();
    expect(
      results.violations.filter(
        (violation) => violation.impact === "serious" || violation.impact === "critical",
      ),
      path,
    ).toEqual([]);
  }
});

test("api error shows the correlation id", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments`, { failPaymentList: true });
  await expect(page.getByText("cor_payment_read")).toBeVisible();
});

test("money never uses floating point", async ({ page }) => {
  await openApp(page);
  await expect(page.getByText("£125.00").first()).toBeVisible();
});

test("captures each screen in light 1280 and dark 375 layouts", async ({ page }) => {
  const screens: Array<{ name: string; path: string }> = [
    { name: "overview", path: `${baseMerchant}/overview` },
    { name: "payments", path: `${baseMerchant}/payments` },
    { name: "payment-details", path: `${baseMerchant}/payments/${paymentId}` },
    { name: "ledger", path: `${baseMerchant}/ledger?account=acc_clearing&journal=jrn_capture` },
    { name: "payouts", path: `${baseMerchant}/payouts` },
  ];
  const directory = join(process.cwd(), "test-results", "screens");
  await mkdir(directory, { recursive: true });
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.addInitScript(() => localStorage.setItem("lf-theme", "light"));
  for (const screen of screens) {
    await openApp(page, screen.path);
    await waitForData(page);
    const loadedHeading =
      screen.name === "overview"
        ? "Next actions"
        : screen.name === "payment-details"
          ? "Payment state"
          : screen.name === "ledger"
            ? "Accounts"
            : screen.name === "payouts"
              ? "Payout requests"
              : "Find payments";
    await expect(page.getByRole("heading", { name: loadedHeading })).toBeVisible();
    await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
    await page.screenshot({
      path: join(directory, `${screen.name}-light-1280.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 375, height: 812 });
  for (const screen of screens) {
    await openApp(page, screen.path, { session: sessionFor("reviewer") });
    await waitForData(page);
    await page.evaluate(() => {
      localStorage.setItem("lf-theme", "dark");
      document.documentElement.dataset.theme = "dark";
    });
    const loadedHeading =
      screen.name === "overview"
        ? "Next actions"
        : screen.name === "payment-details"
          ? "Payment state"
          : screen.name === "ledger"
            ? "Accounts"
            : screen.name === "payouts"
              ? "Payout requests"
              : "Find payments";
    await expect(page.getByRole("heading", { name: loadedHeading })).toBeVisible();
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.screenshot({ path: join(directory, `${screen.name}-dark-375.png`), fullPage: true });
  }
});

test("statement preview lists row errors and stores nothing", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/reconciliation`);
  await waitForHeading(page, "Reconciliation");
  await page.getByLabel("Period start (UTC, inclusive)").fill("2026-01-15T00:00:00Z");
  await page.getByLabel("Period end (UTC, exclusive)").fill("2026-01-16T00:00:00Z");
  await page.getByRole("button", { name: "Preview statement" }).click();
  await expect(page.getByRole("heading", { name: "Preview has row errors" })).toBeVisible();
  await expect(page.getByText("Row 4: Amount must be an integer pence value.")).toBeVisible();
  expect(
    calls.filter((call) => call.path.endsWith("/statements/import") && call.method === "POST"),
  ).toHaveLength(1);
  expect(
    calls.some(
      (call) =>
        call.path.endsWith("/statements/import") &&
        call.method === "POST" &&
        !call.url.searchParams.has("dry_run"),
    ),
  ).toBe(false);
});

test("simulator import and csv import both reach the statement page", async ({ page, context }) => {
  await openOps(page, `${baseMerchant}/reconciliation`, { preview: validStatementPreview });
  await page.getByLabel("Period start (UTC, inclusive)").fill("2026-01-15T00:00:00Z");
  await page.getByLabel("Period end (UTC, exclusive)").fill("2026-01-16T00:00:00Z");
  await page.getByRole("button", { name: "Preview statement" }).click();
  await page.getByRole("button", { name: "Import this version" }).click();
  await expect(page).toHaveURL(/\/reconciliation\/statements\/stm_new$/);
  await waitForHeading(page, "Statement willow-jan");

  const csvPage = await context.newPage();
  await openOps(csvPage, `${baseMerchant}/reconciliation`, { preview: validStatementPreview });
  await csvPage.getByLabel("Source").selectOption("csv");
  await csvPage.getByLabel("Period start (UTC, inclusive)").fill("2026-01-15T00:00:00Z");
  await csvPage.getByLabel("Period end (UTC, exclusive)").fill("2026-01-16T00:00:00Z");
  await csvPage.getByLabel("Revision (optional for simulator)").fill("3");
  await csvPage.getByLabel("Statement identifier").fill("willow-jan");
  await csvPage.getByLabel("Opening balance (pence)").fill("0");
  await csvPage.getByLabel("Closing balance (pence)").fill("10100");
  await csvPage.getByLabel("CSV file (UTF-8, 1 MiB maximum)").setInputFiles({
    name: "statement.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(
      "line_id,operation_reference,kind,amount_minor,currency,effective_at\nL1,cap_WB1042,capture,12500,GBP,2026-01-15T09:00:00Z\n",
    ),
  });
  await csvPage.getByRole("button", { name: "Preview statement" }).click();
  await csvPage.getByRole("button", { name: "Import this version" }).click();
  await expect(csvPage).toHaveURL(/\/reconciliation\/statements\/stm_new$/);
  await waitForHeading(csvPage, "Statement willow-jan");
  await csvPage.close();
});

test("revision conflict from the job is explained", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation`, {
    preview: validStatementPreview,
    conflictImport: true,
  });
  await page.getByLabel("Period start (UTC, inclusive)").fill("2026-01-15T00:00:00Z");
  await page.getByLabel("Period end (UTC, exclusive)").fill("2026-01-16T00:00:00Z");
  await page.getByRole("button", { name: "Preview statement" }).click();
  await page.getByRole("button", { name: "Import this version" }).click();
  await expect(page.getByRole("heading", { name: "Import job" })).toBeVisible();
  await expect(page.getByText(/Statement revision conflict/)).toBeVisible();
  await expect(page.getByText(/statement_revision_conflict/)).toHaveCount(0);
  await expect(
    page.getByText(/Changed content already uses this statement revision/),
  ).toBeVisible();
});

test("import job is followed until the statement exists", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/reconciliation`, {
    preview: validStatementPreview,
  });
  await page.getByLabel("Period start (UTC, inclusive)").fill("2026-01-15T00:00:00Z");
  await page.getByLabel("Period end (UTC, exclusive)").fill("2026-01-16T00:00:00Z");
  await page.getByRole("button", { name: "Preview statement" }).click();
  await page.getByRole("button", { name: "Import this version" }).click();
  await expect(page).toHaveURL(/\/reconciliation\/statements\/stm_new$/);
  await expect
    .poll(() => calls.some((call) => call.path.endsWith("/statement-imports/imp_new")))
    .toBe(true);
  await page.goBack();
  await waitForHeading(page, "Reconciliation");
  await page.waitForTimeout(1500);
  await expect(page).toHaveURL(/\/reconciliation$/);
});

test("import job rejection lists row errors", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/reconciliation`, {
    preview: validStatementPreview,
    importOutcome: "rejected",
  });
  await page.getByLabel("Period start (UTC, inclusive)").fill("2026-01-15T00:00:00Z");
  await page.getByLabel("Period end (UTC, exclusive)").fill("2026-01-16T00:00:00Z");
  await page.getByRole("button", { name: "Preview statement" }).click();
  await page.getByRole("button", { name: "Import this version" }).click();
  await expect(page.getByText("Row 4: Amount is invalid. (Invalid Amount)")).toBeVisible();
  await expect(page.getByText(/invalid_amount/)).toHaveCount(0);

  await page.getByLabel("Period end (UTC, exclusive)").fill("2026-01-17T00:00:00Z");
  await page.getByRole("button", { name: "Preview statement" }).click();
  await page.getByRole("button", { name: "Import this version" }).click();
  const submissions = () =>
    calls.filter(
      (call) => call.path.endsWith("/statements/import") && !call.url.searchParams.has("dry_run"),
    );
  await expect.poll(() => submissions().length).toBe(2);
  expect(submissions()[1].headers["idempotency-key"]).not.toBe(
    submissions()[0].headers["idempotency-key"],
  );
});

test("import job failure can be retried without a second statement", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/reconciliation`, {
    preview: validStatementPreview,
    importOutcome: "failed",
  });
  await page.getByLabel("Period start (UTC, inclusive)").fill("2026-01-15T00:00:00Z");
  await page.getByLabel("Period end (UTC, exclusive)").fill("2026-01-16T00:00:00Z");
  await page.getByRole("button", { name: "Preview statement" }).click();
  await page.getByRole("button", { name: "Import this version" }).click();
  await page.getByRole("button", { name: "Retry import job" }).click();
  await expect(page).toHaveURL(/\/reconciliation\/statements\/stm_new$/);
  const submissions = calls.filter(
    (call) => call.path.endsWith("/statements/import") && !call.url.searchParams.has("dry_run"),
  );
  expect(submissions).toHaveLength(2);
  expect(submissions[0].headers["idempotency-key"]).toBe(submissions[1].headers["idempotency-key"]);
});

test("already imported content says so", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation`, {
    preview: validStatementPreview,
    existingImport: true,
  });
  await page.getByLabel("Period start (UTC, inclusive)").fill("2026-01-15T00:00:00Z");
  await page.getByLabel("Period end (UTC, exclusive)").fill("2026-01-16T00:00:00Z");
  await page.getByRole("button", { name: "Preview statement" }).click();
  await page.getByRole("button", { name: "Import this version" }).click();
  await expect(
    page.getByText(
      "This statement content was already imported. Opened the existing immutable statement.",
    ),
  ).toBeVisible();
});

test("two revisions are compared side by side", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/reconciliation`);
  await page.getByLabel("Earlier version").selectOption(statementOne.id);
  await page.getByLabel("Later version").selectOption(statementTwo.id);
  await expect(page.getByRole("table", { name: /Revision 1 compared with 2/ })).toBeVisible();
  await expect(page.getByText("changed", { exact: true })).toBeVisible();
  expect(
    calls.some(
      (call) =>
        call.path.endsWith("/statements/compare") &&
        call.url.searchParams.get("left") === statementOne.id &&
        call.url.searchParams.get("right") === statementTwo.id,
    ),
  ).toBe(true);
});

test("run shows both closing balances and the signed difference", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/runs/${runFixture.id}`);
  await waitForHeading(page, "Reconciliation run");
  await expect(
    page.getByText("Provider closing balance").locator("..", { hasText: "£101.00" }),
  ).toBeVisible();
  await expect(
    page.getByText("Application closing balance").locator("..", { hasText: "£100.00" }),
  ).toBeVisible();
  await expect(page.getByText("Provider reports £1.00 more than the ledger.")).toBeVisible();
  await expect(page.getByText("+£1.00", { exact: true }).first()).toBeVisible();
});

test("unmatched totals explain the absolute sum on each side", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/runs/${runFixture.id}`);
  await expect(
    page.getByText(/absolute sum of every provider line that is not exact/),
  ).toBeVisible();
  await expect(
    page.getByText(/absolute sum of every application movement that is not exact/),
  ).toBeVisible();
});

test("clean run and zero net difference with open exceptions look different", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/runs/${netZeroRunFixture.id}`);
  await expect(
    page.getByText(/difference is zero, but 1 material exception remains open/),
  ).toBeVisible();
  await expect(page.locator(".balance-check")).toHaveCount(0);
  await page.goto(`${baseMerchant}/reconciliation/runs/${cleanRunFixture.id}`);
  await expect(
    page.getByText("All material exceptions are cleared and this run is clean."),
  ).toBeVisible();
});

test("pending run explains the grace window and is not clean", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/runs/${pendingRunFixture.id}`);
  await expect(
    page.getByText(/Only timing differences remain inside the 300-second grace window/),
  ).toBeVisible();
  await expect(
    page.getByText("All material exceptions are cleared and this run is clean."),
  ).toHaveCount(0);
});

test("closing balance difference with all lines exact is not clean", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/runs/${exactClosingMismatchFixture.id}`);
  await expect(page.getByText(/Closing balances differ, so this run is not clean/)).toBeVisible();
  await expect(page.getByText(/material exceptions are open/)).toBeVisible();
  await expect(
    page.getByText("All material exceptions are cleared and this run is clean."),
  ).toHaveCount(0);
});

test("unchanged rerun says nothing changed", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/statements/${statementOne.id}`, {
    existingRun: true,
  });
  await page.getByRole("button", { name: "Run reconciliation" }).click();
  await expect(page.getByText(/nothing changed; showing the existing run/)).toBeVisible();
});

test("exceptions filter by reason status and owner in the address", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/reconciliation`);
  await page.getByLabel("Status", { exact: false }).last().selectOption("investigating");
  await page.getByLabel("Reason", { exact: false }).selectOption("amount_mismatch");
  await page.getByLabel("Assigned user ID").fill("usr_operator");
  await page.getByRole("button", { name: "Apply owner filter" }).click();
  await expect.poll(() => new URL(page.url()).searchParams.get("reason")).toBe("amount_mismatch");
  expect(new URL(page.url()).searchParams.get("exception_status")).toBe("investigating");
  expect(new URL(page.url()).searchParams.get("assigned_to")).toBe("usr_operator");
  await expect
    .poll(() =>
      calls.some(
        (call) =>
          call.path.endsWith("/exceptions") &&
          call.url.searchParams.get("status") === "investigating" &&
          call.url.searchParams.get("reason") === "amount_mismatch" &&
          call.url.searchParams.get("assigned_to") === "usr_operator",
      ),
    )
    .toBe(true);
});

test("exception can be assigned and noted", async ({ page }) => {
  const { calls } = await openOps(
    page,
    `${baseMerchant}/reconciliation/exceptions/${exceptionFixture.id}`,
  );
  await page.getByLabel("Assign to").selectOption("usr_owner");
  await page.getByRole("button", { name: "Assign exception" }).click();
  await expect
    .poll(() => calls.some((call) => call.path.endsWith("/assign") && call.method === "POST"))
    .toBe(true);
  await page.getByLabel("Investigation note").fill("Corrected revision is being imported.");
  await page.getByRole("button", { name: "Add note" }).click();
  await expect(page.getByText("Corrected revision is being imported.")).toBeVisible();
});

test("note does not offer resolution", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/exceptions/${exceptionFixture.id}`);
  await page.getByLabel("Investigation note").fill("Checking source statement lines.");
  await page.getByRole("button", { name: "Add note" }).click();
  await expect(page.getByText("Checking source statement lines.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Resolve with evidence" })).toHaveCount(0);
});

test("reviewer resolves with the proving run as evidence", async ({ page }) => {
  const { calls } = await openOps(
    page,
    `${baseMerchant}/reconciliation/exceptions/${exceptionFixture.id}`,
    { session: opsSession("reviewer") },
  );
  await expect(page.getByText(/Evidence: later run/)).toContainText(cleanRunFixture.id);
  await page.getByLabel("Resolution reason").fill("Revision 2 matched the provider movements.");
  await page.getByRole("button", { name: "Resolve with evidence" }).click();
  await expect
    .poll(() =>
      calls.some(
        (call) =>
          call.path.endsWith("/resolve") &&
          (call.body as { evidence_run_id?: string } | undefined)?.evidence_run_id ===
            cleanRunFixture.id,
      ),
    )
    .toBe(true);
  await expect(page.getByText(/Resolved by willow-reviewer/)).toBeVisible();
});

test("exception history shows every run that saw it", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/exceptions/${exceptionFixture.id}`);
  await expect(page.getByRole("heading", { name: "Runs that saw this problem" })).toBeVisible();
  await expect(page.getByRole("link", { name: `Open run ${runFixture.id}` })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open run run_later_mismatch" })).toBeVisible();
});

test("resolved exception keeps the original run result", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/runs/${resolvedOriginalRunFixture.id}`);
  await expect(
    page.getByText("Provider reports £1.00 more than the ledger. Resolved, 0 open."),
  ).toBeVisible();
  await expect(
    page.getByText("All material exceptions are cleared and this run is clean."),
  ).toHaveCount(0);
});

test("operator sees why resolving is unavailable", async ({ page }) => {
  await openOps(page, `${baseMerchant}/reconciliation/exceptions/${exceptionFixture.id}`);
  await expect(
    page.getByText("Your session does not have exceptions.resolve permission."),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "Resolve with evidence" })).toHaveCount(0);
});

test("reconciliation export downloads with run and revision", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/reconciliation/runs/${runFixture.id}`);
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("link", { name: "CSV" }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toContain("reconciliation-run");
  expect(
    calls.some(
      (call) =>
        call.path.endsWith(`/reconciliation-runs/${runFixture.id}/export`) &&
        call.url.searchParams.get("format") === "csv",
    ),
  ).toBe(true);
});

test("activity shows the oldest outbox age and unavailable broker", async ({ page }) => {
  await openOps(page, `${baseMerchant}/activity`);
  await waitForHeading(page, "System activity");
  await expect(page.getByText("Oldest 143 seconds")).toBeVisible();
  await expect(page.getByText("Unavailable", { exact: true })).toBeVisible();
});

test("unknown operation links to its record", async ({ page }) => {
  await openOps(page, `${baseMerchant}/activity`);
  await expect(page.getByRole("link", { name: "op_unknown" })).toHaveAttribute(
    "href",
    `${baseMerchant}/payments/pay_wb1042`,
  );
});

test("dead letter redrive asks for a reason and shows who did it", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/activity`);
  await page.getByRole("button", { name: "Review redrive" }).click();
  await expect(page.getByRole("dialog")).toContainText("Confirm dead letter redrive");
  await expect(page.getByRole("button", { name: "Confirm redrive" })).toBeDisabled();
  await page.getByLabel("Reason for redrive").fill("Reviewed schema and restored the consumer.");
  await page.getByRole("button", { name: "Confirm redrive" }).click();
  await expect
    .poll(() => calls.some((call) => call.path.endsWith("/redrive") && call.method === "POST"))
    .toBe(true);
  await expect(page.locator(".action-feedback")).toContainText("willow-operator");
  await expect(page.getByRole("link", { name: "View audit history" })).toHaveAttribute(
    "href",
    /object_id=dlq_1/,
  );
});

test("demo run walks through six steps with expected and actual values", async ({ page }) => {
  await openOps(page, `${baseMerchant}/demo`);
  await page.getByRole("button", { name: demoRunFixture.id }).click();
  for (const step of demoStepsFixture) {
    await expect(
      page.getByRole("heading", { name: new RegExp(`Step ${step.number}: ${step.title}`) }),
    ).toBeVisible();
  }
  await expect(page.getByRole("columnheader", { name: "Expected" }).first()).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "Actual" }).first()).toBeVisible();
  await expect(page.getByText("2500", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("link", { name: "Open payment" })).toHaveAttribute(
    "href",
    `/m/${encodeURIComponent(demoRunFixture.merchant_id)}/payments/pay_wb1042`,
  );
});

test("demo step for another person says who must act", async ({ page }) => {
  await openOps(page, `${baseMerchant}/demo?run=${demoRunFixture.id}`);
  await expect(page.getByText(/A second person must take this action/)).toBeVisible();
  await expect(
    page.getByText(/Open a private window, sign in as the reviewer there/),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: /^Continue:/ })).toBeDisabled();
  await expect(page.getByText("Only the reviewer can take this action.")).toBeVisible();
});

test("demo step not run yet is not shown as a mismatch", async ({ page }) => {
  await openOps(page, `${baseMerchant}/demo?run=${demoRunFixture.id}`);
  await expect(page.getByText("Unbalanced journals · not checked yet")).toBeVisible();
  await expect(page.getByText("not run", { exact: true })).toHaveCount(0);
});

test("new demo merchant is reachable without a reload", async ({ page }) => {
  const before = opsSession();
  await openOps(page, `${baseMerchant}/demo`, { session: before });
  await page.route("**/api/lf/v1/auth/me", (route) =>
    route.fulfill({
      json: {
        ...before,
        memberships: [
          ...before.memberships,
          {
            ...before.memberships[0],
            merchant_id: demoRunFixture.merchant_id,
            merchant_name: demoRunFixture.merchant_name,
          },
        ],
      },
    }),
  );
  await page.getByRole("button", { name: "Start a new demo run" }).click();
  await page.getByRole("link", { name: "Open the isolated run dashboard" }).click();
  await expect(page.getByRole("heading", { name: "Overview", level: 1 })).toBeVisible();
  await expect(page.getByText("Merchant not available")).toHaveCount(0);
});

test("demo failure shows the mismatching check", async ({ page }) => {
  await openOps(page, `${baseMerchant}/demo?run=${demoRunFixture.id}`);
  await expect(page.getByRole("heading", { name: /Step 4: Reconcile/ })).toBeVisible();
  await expect(page.getByText("Refund amount matches · mismatch")).toBeVisible();
  await expect(page.getByText("-2500", { exact: true })).toBeVisible();
  await expect(page.getByText("-2400", { exact: true })).toBeVisible();
});

test("demo evidence downloads", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/demo?run=${demoRunFixture.id}`);
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("link", { name: "Download sanitised evidence" }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toContain("ledgerflow-evidence");
  expect(calls.some((call) => call.path.endsWith(`/demo/runs/${demoRunFixture.id}/evidence`))).toBe(
    true,
  );
});

test("demo lab explains when it is disabled", async ({ page }) => {
  await openOps(page, `${baseMerchant}/demo`, { demoDisabled: true });
  await expect(page.getByText(/demo lab is disabled in this local environment/i)).toBeVisible();
  await expect(page.getByRole("button", { name: "Start a new demo run" })).toHaveCount(0);
});

test("earlier demo runs stay listed", async ({ page }) => {
  await openOps(page, `${baseMerchant}/demo`);
  await expect(page.getByRole("button", { name: "demo_run_older" })).toBeVisible();
  await page.getByRole("button", { name: "Start a new demo run" }).click();
  await expect(page.getByRole("button", { name: "demo_run_older" })).toBeVisible();
  await expect(page.getByRole("button", { name: demoRunFixture.id })).toBeVisible();
});

test("owner adds a member and sees the initial password once", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/settings`, {
    session: opsSession("owner"),
  });
  await page.getByLabel("Add existing or new user").fill("new-helper");
  await page.getByRole("button", { name: "Review member change" }).click();
  await expect(page.getByRole("dialog")).toContainText("Add new-helper as operator");
  await page.getByRole("button", { name: "Confirm change" }).click();
  await expect(page.getByText("one-time-password")).toBeVisible();
  expect(calls.some((call) => call.path.endsWith("/members") && call.method === "POST")).toBe(true);
  await page.getByRole("button", { name: "Close and clear" }).click();
  await expect(page.getByText("one-time-password")).toHaveCount(0);
});

test("last owner cannot be removed and the reason is shown", async ({ page }) => {
  await openOps(page, `${baseMerchant}/settings`, { session: opsSession("owner") });
  const ownerRow = page.getByRole("row", { name: /willow-owner/ });
  await expect(ownerRow.getByRole("button", { name: "Remove" })).toBeDisabled();
  await expect(ownerRow.getByText("The last owner cannot be removed or demoted.")).toBeVisible();
  await ownerRow.getByLabel("Role for willow-owner").selectOption("operator");
  await expect(page.getByRole("dialog")).toContainText(
    "The last owner cannot be removed or demoted.",
  );
  await expect(page.getByRole("button", { name: "Confirm change" })).toBeDisabled();
});

test("new api key secret is shown once and gone after closing", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/settings?tab=keys`, {
    session: opsSession("owner"),
  });
  await page.getByLabel("New key label").fill("operator-console");
  await page.getByRole("button", { name: "Review new key" }).click();
  await page.getByRole("button", { name: "Create key" }).click();
  await expect(page.getByText("lfk_one-time-secret")).toBeVisible();
  expect(calls.some((call) => call.path.endsWith("/api-keys") && call.method === "POST")).toBe(
    true,
  );
  await page.getByRole("button", { name: "Close and clear" }).click();
  await expect(page.getByText("lfk_one-time-secret")).toHaveCount(0);
});

test("key rotation and revocation need confirmation", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/settings?tab=keys`, {
    session: opsSession("owner"),
  });
  await page.getByRole("button", { name: "Rotate" }).click();
  await expect(page.getByRole("dialog")).toContainText("Rotate warehouse");
  expect(calls.some((call) => call.path.endsWith("/rotate"))).toBe(false);
  await page.getByRole("button", { name: "Cancel" }).click();
  await page.getByRole("button", { name: "Revoke" }).click();
  await expect(page.getByRole("dialog")).toContainText("This action cannot be undone");
  expect(calls.some((call) => call.path.endsWith("/revoke"))).toBe(false);
  await page.getByRole("button", { name: "Confirm revocation" }).click();
  await expect.poll(() => calls.some((call) => call.path.endsWith("/revoke"))).toBe(true);
});

test("audit history filters and pages", async ({ page }) => {
  const { calls } = await openOps(page, `${baseMerchant}/settings?tab=audit`);
  await page.getByLabel("Actor ID").fill("usr_owner");
  await page.getByLabel("Action").fill("member.added");
  await page.getByLabel("Object ID").fill("usr_new");
  await page.getByLabel("From (UTC)").fill("2026-01-01T00:00:00Z");
  await page.getByLabel("To (UTC, exclusive)").fill("2026-02-01T00:00:00Z");
  await page.getByRole("button", { name: "Apply audit filters" }).click();
  await expect.poll(() => new URL(page.url()).searchParams.get("action")).toBe("member.added");
  await page.getByRole("button", { name: "Next page" }).click();
  await expect
    .poll(() =>
      calls.some(
        (call) =>
          call.path.endsWith("/audit") &&
          call.url.searchParams.get("cursor") === "audit-next" &&
          call.url.searchParams.get("actor") === "usr_owner" &&
          call.url.searchParams.get("object_id") === "usr_new",
      ),
    )
    .toBe(true);
  expect(new URL(page.url()).searchParams.get("audit_cursor")).toBe("audit-next");
});

test("non-owner has no management controls", async ({ page }) => {
  await openOps(page, `${baseMerchant}/settings`, { session: opsSession("reviewer") });
  await expect(page.getByRole("button", { name: "Review member change" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "API keys" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Rotate" })).toHaveCount(0);
});

test("showcase session is read only everywhere", async ({ page }) => {
  await openOps(page, `${baseMerchant}/payments`, { session: opsSession("owner", true) });
  await expect(page.getByLabel("Order reference")).toHaveCount(0);
  await expect(page.getByText(/Read-only showcase/).first()).toBeVisible();
  await page.goto(`${baseMerchant}/reconciliation`);
  await expect(page.getByLabel("Source")).toHaveCount(0);
  await page.goto(`${baseMerchant}/activity`);
  await expect(page.getByRole("button", { name: "Review redrive" })).toHaveCount(0);
  await page.goto(`${baseMerchant}/demo`);
  await expect(page.getByRole("button", { name: "Start a new demo run" })).toHaveCount(0);
  await page.goto(`${baseMerchant}/settings?tab=keys`);
  await expect(page.getByLabel("New key label")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Review member change" })).toHaveCount(0);
});

test("search keeps focus while results update", async ({ page }) => {
  await openApp(page, `${baseMerchant}/payments?q=WB`);
  const search = page.getByLabel("Search order, operation or provider reference");
  await search.fill("WB-1042");
  await expect.poll(() => new URL(page.url()).searchParams.get("q")).toBe("WB-1042");
  await expect(search).toBeFocused();
  await expect
    .poll(() => search.evaluate((input: HTMLInputElement) => input.selectionStart))
    .toBe(7);
  await page.evaluate(() => {
    const url = new URL(window.location.href);
    url.searchParams.delete("q");
    window.history.pushState(null, "", url);
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(search).toHaveValue("");
  await expect(search).toBeFocused();
});

test("stream reconnects after an http error", async ({ page }) => {
  let attempts = 0;
  const { calls } = await openOps(page, `${baseMerchant}/activity`, {
    stream: async (route) => {
      attempts += 1;
      if (attempts === 1) {
        await route.abort("failed");
      } else {
        await route.fulfill({
          status: 200,
          contentType: "text/event-stream",
          headers: { "cache-control": "no-cache" },
          body: ": heartbeat\n\n",
        });
      }
      return true;
    },
  });
  await expect(page.locator(".live-state")).toHaveText("Polling");
  await expect
    .poll(() => calls.filter((call) => call.path.endsWith("/events")).length, { timeout: 6000 })
    .toBeGreaterThan(1);
  await expect
    .poll(() => calls.filter((call) => call.path.endsWith("/activity")).length, { timeout: 5000 })
    .toBeGreaterThan(1);
});

test("stream does not reconnect after the session ends", async ({ page }) => {
  let events = 0;
  const { calls } = await openOps(page, `${baseMerchant}/activity`, {
    stream: async (route) => {
      events += 1;
      await route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        headers: { "cache-control": "no-cache" },
        body: 'event: closed\ndata: {"reason":"session"}\n\n',
      });
      return true;
    },
  });
  await expect
    .poll(() => calls.filter((call) => call.path === "/v1/auth/me").length, { timeout: 3000 })
    .toBeGreaterThan(1);
  await page.waitForTimeout(1300);
  expect(events).toBe(1);
  expect(calls.filter((call) => call.path.endsWith("/events"))).toHaveLength(1);
});

test("burst of changes causes at most one refetch per second", async ({ page }) => {
  const changeEvents = Array.from(
    { length: 16 },
    (_, index) =>
      `id: burst-${index}\nevent: change\ndata: {"type":"operation.updated","object_type":"operation","object_id":"op_unknown","at":"2026-01-16T00:00:00Z"}\n\n`,
  ).join("");
  const requests: number[] = [];
  page.on("request", (request) => {
    if (/\/v1\/merchants\/[^/]+\/activity$/.test(new URL(request.url()).pathname))
      requests.push(Date.now());
  });
  await openOps(page, `${baseMerchant}/activity`, {
    stream: async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        headers: { "cache-control": "no-cache" },
        body: changeEvents,
      });
      return true;
    },
  });
  await page.waitForTimeout(1300);
  expect(requests.length).toBeLessThanOrEqual(2);
  for (let index = 1; index < requests.length; index += 1)
    expect(requests[index] - requests[index - 1]).toBeGreaterThanOrEqual(950);
});

test("overview chart is complete and wide actions stay sized to text", async ({ page }) => {
  await openApp(page);
  const firstBar = page.locator(".recharts-bar-rectangle").first();
  await expect(firstBar).toBeVisible();
  const barHeight = await firstBar
    .locator("path")
    .evaluate((path) => (path instanceof SVGGraphicsElement ? path.getBBox().height : 0));
  expect(barHeight).toBeGreaterThan(0);
  const formSize = await page.getByRole("form", { name: "Overview interval" }).evaluate((form) => ({
    form: form.clientWidth,
    button: form.querySelector("button")?.getBoundingClientRect().width ?? 0,
  }));
  expect(formSize.button).toBeLessThan(formSize.form);
});

test("counts are pluralised and timeline times use UTC", async ({ page }) => {
  await openApp(page);
  await expect(page.getByText("1 item", { exact: true })).toBeVisible();
  await expect(page.getByText("1 record", { exact: true }).first()).toBeVisible();
  await page.goto(`${baseMerchant}/payments/${paymentId}`);
  const time = page.locator(".timeline time").first();
  await expect(time).toContainText("UTC");
  await expect(time).not.toHaveText(/2026-12-22T/);
});

test("theme button names the theme it switches to", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("lf-theme", "light"));
  await openApp(page);
  const toggle = page.getByRole("button", { name: /Use dark theme/ });
  await expect(toggle).toHaveText("Use dark theme");
  await toggle.click();
  await expect(page.getByRole("button", { name: /Use light theme/ })).toHaveText("Use light theme");
});

test("ops pages have no serious accessibility violations", async ({ page }) => {
  const routes = [
    `${baseMerchant}/reconciliation`,
    `${baseMerchant}/reconciliation/statements/${statementOne.id}`,
    `${baseMerchant}/reconciliation/runs/${runFixture.id}`,
    `${baseMerchant}/reconciliation/exceptions/${exceptionFixture.id}`,
    `${baseMerchant}/activity`,
    `${baseMerchant}/demo?run=${demoRunFixture.id}`,
    `${baseMerchant}/settings`,
    `${baseMerchant}/settings?tab=keys`,
    `${baseMerchant}/settings?tab=audit`,
  ];
  for (const path of routes) {
    await openOps(page, path, {
      session: path.includes("exceptions")
        ? opsSession("reviewer")
        : path.includes("settings")
          ? opsSession("owner")
          : opsSession(),
    });
    await waitForData(page);
    const results = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
      .analyze();
    expect(
      results.violations.filter(
        (violation) => violation.impact === "serious" || violation.impact === "critical",
      ),
      path,
    ).toEqual([]);
  }
});

test("ops pages fit a narrow screen", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  for (const path of [
    `${baseMerchant}/reconciliation`,
    `${baseMerchant}/reconciliation/statements/${statementOne.id}`,
    `${baseMerchant}/reconciliation/runs/${runFixture.id}`,
    `${baseMerchant}/reconciliation/exceptions/${exceptionFixture.id}`,
    `${baseMerchant}/activity`,
    `${baseMerchant}/demo?run=${demoRunFixture.id}`,
    `${baseMerchant}/settings`,
    `${baseMerchant}/settings?tab=keys`,
    `${baseMerchant}/settings?tab=audit`,
  ]) {
    await openOps(page, path, {
      session: path.includes("exceptions")
        ? opsSession("reviewer")
        : path.includes("settings")
          ? opsSession("owner")
          : opsSession(),
    });
    await waitForData(page);
    const metrics = await page.evaluate(() => ({
      width: document.documentElement.clientWidth,
      scroll: document.documentElement.scrollWidth,
    }));
    expect(metrics.scroll, path).toBeLessThanOrEqual(metrics.width);
  }
});

test("captures ops screens in light 1280 and dark 375 layouts", async ({ page }) => {
  const directory = join(process.cwd(), "test-results", "screens");
  await mkdir(directory, { recursive: true });
  const screens: Array<{ name: string; path: string; role: "operator" | "owner" | "reviewer" }> = [
    { name: "reconciliation", path: `${baseMerchant}/reconciliation`, role: "operator" },
    {
      name: "statement-detail",
      path: `${baseMerchant}/reconciliation/statements/${statementOne.id}`,
      role: "operator",
    },
    {
      name: "reconciliation-run",
      path: `${baseMerchant}/reconciliation/runs/${runFixture.id}`,
      role: "operator",
    },
    {
      name: "reconciliation-exception",
      path: `${baseMerchant}/reconciliation/exceptions/${exceptionFixture.id}`,
      role: "reviewer",
    },
    { name: "system-activity", path: `${baseMerchant}/activity`, role: "operator" },
    { name: "demo-lab", path: `${baseMerchant}/demo?run=${demoRunFixture.id}`, role: "operator" },
    { name: "settings-members", path: `${baseMerchant}/settings`, role: "owner" },
    { name: "settings-keys", path: `${baseMerchant}/settings?tab=keys`, role: "owner" },
    { name: "settings-audit", path: `${baseMerchant}/settings?tab=audit`, role: "owner" },
  ];
  await page.addInitScript(() => localStorage.setItem("lf-theme", "light"));
  await page.setViewportSize({ width: 1280, height: 900 });
  for (const screen of screens) {
    await openOps(page, screen.path, { session: opsSession(screen.role) });
    await waitForData(page);
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
    await page.screenshot({
      path: join(directory, `${screen.name}-light-1280.png`),
      fullPage: true,
    });
  }
  await page.goto("/login");
  await expect(page.getByRole("button", { name: "Open read-only showcase" })).toBeVisible();
  await page.screenshot({ path: join(directory, "showcase-entry-light-1280.png"), fullPage: true });

  await page.setViewportSize({ width: 375, height: 812 });
  for (const screen of screens) {
    await openOps(page, screen.path, { session: opsSession(screen.role) });
    await waitForData(page);
    await page.evaluate(() => {
      localStorage.setItem("lf-theme", "dark");
      document.documentElement.dataset.theme = "dark";
    });
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.screenshot({ path: join(directory, `${screen.name}-dark-375.png`), fullPage: true });
  }
  await page.goto("/login");
  await page.evaluate(() => {
    localStorage.setItem("lf-theme", "dark");
    document.documentElement.dataset.theme = "dark";
  });
  await page.screenshot({ path: join(directory, "showcase-entry-dark-375.png"), fullPage: true });
});

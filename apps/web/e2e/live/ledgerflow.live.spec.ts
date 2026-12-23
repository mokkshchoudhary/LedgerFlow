import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import {
  expect,
  test,
  type APIResponse,
  type BrowserContext,
  type Page,
  type Response as BrowserResponse,
} from "@playwright/test";
import type { DemoRun, ReconciliationRun, Session } from "../../src/lib/api-types";
import { readLiveCredentials, type LiveCredentials, type LiveRole } from "./global-setup";

const webURL = process.env.LEDGERFLOW_WEB_URL ?? "http://127.0.0.1:3100";
const apiHostURL = process.env.LEDGERFLOW_API_HOST_URL ?? "http://127.0.0.1:8100";
const captureEvidence = process.env.LEDGERFLOW_CAPTURE === "1";
const repositoryRoot = resolve(process.cwd(), "..", "..");
const evidenceDirectory = resolve(process.cwd(), "..", "..", "docs", "evidence");
const applicationStart = "2026-01-01T00:00:00Z";
const applicationEnd = "2027-01-01T00:00:00Z";

type LoginResult = { page: Page; session: Session };
let liveCredentials: LiveCredentials;
const cachedSessions: Partial<Record<LiveRole, Session>> = {};
const cachedCookies: Partial<Record<LiveRole, Awaited<ReturnType<BrowserContext["cookies"]>>>> = {};
let walkthroughRunId = "";
let walkthroughMerchantId = "";
let walkthroughPaymentId = "";
let walkthroughPayoutId = "";
let unknownShownBeforeRetry = false;
type SqlLedger = {
  capture_minor: number;
  refund_minor: number;
  payout_minor: number;
  payable_minor: number;
  reserved_minor: number;
  available_minor: number;
  clearing_minor: number;
  revenue_minor: number;
  journal_count: number;
  posting_count: number;
  debit_total: number;
  credit_total: number;
  active_reservations: number;
  first_difference_minor: number | null;
  final_difference_minor: number | null;
  open_exceptions: number;
  unbalanced_journals: number;
};

function requiredCredential(role: LiveRole): { username: string; password: string } {
  const user = liveCredentials?.users[role];
  if (!user) throw new Error("Live Playwright credentials were not initialized.");
  return user;
}

function apiURL(path: string): string {
  return new URL(`/api/lf${path}`, webURL).toString();
}

async function login(
  context: BrowserContext,
  role: LiveRole,
  forceNew = false,
): Promise<LoginResult> {
  const page = await context.newPage();
  if (!forceNew && cachedSessions[role] && cachedCookies[role]) {
    await context.addCookies(cachedCookies[role]!);
    return { page, session: cachedSessions[role]! };
  }
  const user = requiredCredential(role);
  let response: APIResponse;
  try {
    response = await context.request.post(new URL("/v1/auth/login", apiHostURL).toString(), {
      data: user,
      headers: { origin: new URL(webURL).origin },
    });
  } catch {
    throw new Error(`Live ${role} session could not be established.`);
  }
  if (response.status() !== 200) throw new Error(`Live ${role} session could not be established.`);
  const session = (await response.json()) as Session;
  cachedSessions[role] = session;
  cachedCookies[role] = await context.cookies(webURL);
  return { page, session };
}

async function startRunFromDemoPage(page: Page, context: BrowserContext): Promise<DemoRun> {
  const merchantId = liveCredentials.merchantId;
  await page.goto(`/m/${encodeURIComponent(merchantId)}/demo`);
  await expect(page.getByRole("heading", { name: "Demo lab" })).toBeVisible();
  await page.getByRole("button", { name: "Start a new demo run" }).click();
  await page.waitForURL((url) => url.searchParams.has("run"));
  const runId = new URL(page.url()).searchParams.get("run");
  if (!runId) throw new Error("The demo lab did not open its new run.");
  return readRun(context, runId);
}

async function readRun(context: BrowserContext, runId: string): Promise<DemoRun> {
  const response = await context.request.get(apiURL(`/v1/demo/runs/${encodeURIComponent(runId)}`));
  if (response.status() !== 200) throw new Error("The live demo run could not be read.");
  return (await response.json()) as DemoRun;
}

function isRunRead(response: BrowserResponse, runId: string): boolean {
  const url = new URL(response.url());
  return (
    response.request().method() === "GET" &&
    url.pathname === `/api/lf/v1/demo/runs/${encodeURIComponent(runId)}`
  );
}

async function waitForRun(
  page: Page,
  runId: string,
  matches: (run: DemoRun) => boolean,
): Promise<void> {
  await expect.poll(async () => matches(await readRun(page.context(), runId))).toBe(true);
  await expect(page.locator("body")).toContainText("Step");
}

async function clickDemoAdvance(
  page: Page,
  runId: string,
  matches: (run: DemoRun) => boolean,
): Promise<void> {
  const updated = page.waitForResponse(async (response) => {
    if (!isRunRead(response, runId) || !response.ok()) return false;
    try {
      return matches((await response.json()) as DemoRun);
    } catch {
      return false;
    }
  });
  const submitted = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname ===
        `/api/lf/v1/demo/runs/${encodeURIComponent(runId)}/advance`,
  );
  console.log("Live walkthrough: clicking the next visible demo action.");
  await page.getByRole("button", { name: /^Continue:/ }).click();
  console.log("Live walkthrough: demo action button click completed.");
  const response = await submitted;
  console.log(`Live walkthrough: advance returned HTTP ${response.status()}.`);
  if (response.status() !== 200)
    throw new Error("A visible demo action was rejected by the live API.");
  const refreshed = await updated;
  console.log("Live walkthrough: the page received the updated run.");
  const next = (await refreshed.json()) as DemoRun;
  const stepNumber = next.next_action?.step ?? 6;
  await expect(page.locator(`#demo-step-${stepNumber}`)).toBeVisible();
}

async function captureScreenshot(page: Page, fileName: string): Promise<void> {
  if (!captureEvidence) return;
  await mkdir(evidenceDirectory, { recursive: true });
  await expect(page.getByText(/^(Loading|Refreshing) /)).toHaveCount(0);
  await page.screenshot({ path: join(evidenceDirectory, fileName), fullPage: false });
}

function runChecks(page: Page, stepNumber: number, checkName: string) {
  return page
    .getByRole("region", { name: new RegExp(`Step ${stepNumber}:`) })
    .getByRole("row")
    .filter({ hasText: new RegExp(checkName, "i") })
    .first();
}

async function expectDemoCheck(
  page: Page,
  stepNumber: number,
  checkName: string,
  expectedActual: string,
): Promise<void> {
  const row = runChecks(page, stepNumber, checkName);
  await expect(row).toContainText(expectedActual);
  await expect(row).toContainText("passed");
}

function readOnlyLedgerSnapshot(merchantId: string): SqlLedger {
  if (!/^[A-Za-z0-9_-]+$/.test(merchantId))
    throw new Error("The live merchant identifier was invalid.");
  const sql = `
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT json_build_object(
  'capture_minor', COALESCE((SELECT SUM(amount_minor) FROM operations WHERE merchant_id = '${merchantId}' AND kind = 'capture' AND status = 'succeeded'), 0),
  'refund_minor', COALESCE((SELECT SUM(amount_minor) FROM operations WHERE merchant_id = '${merchantId}' AND kind = 'refund' AND status = 'succeeded'), 0),
  'payout_minor', COALESCE((SELECT SUM(amount_minor) FROM operations WHERE merchant_id = '${merchantId}' AND kind = 'payout' AND status = 'succeeded'), 0),
  'payable_minor', COALESCE((SELECT SUM(CASE WHEN p.side = 'credit' THEN p.amount_minor ELSE -p.amount_minor END) FROM postings p JOIN accounts a ON a.id = p.account_id WHERE p.merchant_id = '${merchantId}' AND a.code = 'merchant_payable'), 0),
  'reserved_minor', COALESCE((SELECT SUM(amount_minor) FROM reservations WHERE merchant_id = '${merchantId}' AND status = 'active'), 0),
  'available_minor', COALESCE((SELECT SUM(CASE WHEN p.side = 'credit' THEN p.amount_minor ELSE -p.amount_minor END) FROM postings p JOIN accounts a ON a.id = p.account_id WHERE p.merchant_id = '${merchantId}' AND a.code = 'merchant_payable'), 0) - COALESCE((SELECT SUM(amount_minor) FROM reservations WHERE merchant_id = '${merchantId}' AND status = 'active'), 0),
  'clearing_minor', COALESCE((SELECT SUM(CASE WHEN p.side = 'debit' THEN p.amount_minor ELSE -p.amount_minor END) FROM postings p JOIN accounts a ON a.id = p.account_id WHERE p.merchant_id = '${merchantId}' AND a.code = 'provider_clearing'), 0),
  'revenue_minor', COALESCE((SELECT SUM(CASE WHEN p.side = 'credit' THEN p.amount_minor ELSE -p.amount_minor END) FROM postings p JOIN accounts a ON a.id = p.account_id WHERE p.merchant_id = '${merchantId}' AND a.code = 'platform_fee_revenue'), 0),
  'journal_count', (SELECT COUNT(*) FROM journals WHERE merchant_id = '${merchantId}'),
  'posting_count', (SELECT COUNT(*) FROM postings WHERE merchant_id = '${merchantId}'),
  'debit_total', COALESCE((SELECT SUM(amount_minor) FROM postings WHERE merchant_id = '${merchantId}' AND side = 'debit'), 0),
  'credit_total', COALESCE((SELECT SUM(amount_minor) FROM postings WHERE merchant_id = '${merchantId}' AND side = 'credit'), 0),
  'active_reservations', (SELECT COUNT(*) FROM reservations WHERE merchant_id = '${merchantId}' AND status = 'active'),
  'first_difference_minor', (SELECT difference_minor FROM reconciliation_runs WHERE merchant_id = '${merchantId}' ORDER BY created_at, id LIMIT 1),
  'final_difference_minor', (SELECT difference_minor FROM reconciliation_runs WHERE merchant_id = '${merchantId}' ORDER BY created_at DESC, id DESC LIMIT 1),
  'open_exceptions', (SELECT COUNT(*) FROM reconciliation_exceptions WHERE merchant_id = '${merchantId}' AND material = TRUE AND status IN ('open','investigating')),
  'unbalanced_journals', (SELECT COUNT(*) FROM (SELECT journal_id FROM postings WHERE merchant_id = '${merchantId}' GROUP BY journal_id HAVING SUM(CASE WHEN side = 'debit' THEN amount_minor ELSE 0 END) <> SUM(CASE WHEN side = 'credit' THEN amount_minor ELSE 0 END)) AS unbalanced)
)::text;
COMMIT;
`;
  let output: string;
  try {
    output = execFileSync(
      "docker",
      [
        "compose",
        "exec",
        "-T",
        "db",
        "psql",
        "-U",
        "postgres",
        "-d",
        "ledgerflow",
        "-X",
        "-qAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        sql,
      ],
      {
        cwd: repositoryRoot,
        encoding: "utf8",
        windowsHide: true,
        stdio: ["ignore", "pipe", "ignore"],
        env: Object.fromEntries(
          Object.entries(process.env).filter(([key]) => !key.startsWith("LEDGERFLOW_LIVE_")),
        ) as NodeJS.ProcessEnv,
      },
    );
  } catch {
    throw new Error("The read-only PostgreSQL evidence query failed.");
  }
  const json = output.split(/\r?\n/).find((line) => line.startsWith("{"));
  if (!json) throw new Error("The read-only PostgreSQL evidence query returned no snapshot.");
  return JSON.parse(json) as SqlLedger;
}

function expectCanonicalLedger(ledger: SqlLedger): void {
  expect(ledger.capture_minor).toBe(12_500);
  expect(ledger.refund_minor).toBe(2_500);
  expect(ledger.payout_minor).toBe(9_750);
  expect(ledger.clearing_minor).toBe(250);
  expect(ledger.revenue_minor).toBe(250);
  expect(ledger.payable_minor).toBe(0);
  expect(ledger.reserved_minor).toBe(0);
  expect(ledger.active_reservations).toBe(0);
  expect(ledger.journal_count).toBe(3);
  expect(ledger.posting_count).toBe(7);
  expect(ledger.debit_total).toBe(24_750);
  expect(ledger.credit_total).toBe(24_750);
  expect(ledger.first_difference_minor).toBe(100);
  expect(ledger.final_difference_minor).toBe(0);
  expect(ledger.open_exceptions).toBe(0);
  expect(ledger.unbalanced_journals).toBe(0);
}

async function submitDemoRunForManualJourney(
  context: BrowserContext,
  session: Session,
): Promise<DemoRun> {
  const response = await context.request.post(apiURL("/v1/demo/runs"), {
    data: { scenario: "lost-response" },
    headers: {
      origin: new URL(webURL).origin,
      "x-csrf-token": session.csrf_token,
      "idempotency-key": randomUUID(),
    },
  });
  if (response.status() !== 201)
    throw new Error("An isolated live merchant could not be prepared.");
  return (await response.json()) as DemoRun;
}

async function waitForJsonStatus<T extends { status: string }>(
  page: Page,
  apiPath: string,
  expected: string,
): Promise<void> {
  await expect
    .poll(async () => (await readApiJson<T>(page.context(), apiPath)).status)
    .toBe(expected);
}

async function waitForSuccessfulRefund(page: Page, apiPath: string): Promise<void> {
  await expect
    .poll(async () => {
      const payment = await readApiJson<{ refunds: Array<{ status: string }> }>(
        page.context(),
        apiPath,
      );
      return payment.refunds.some((refund) => refund.status === "succeeded");
    })
    .toBe(true);
}

async function importCsvThroughScreen(
  page: Page,
  merchantId: string,
  options: { revision: number; closing: number; csv: string; statementIdentifier: string },
): Promise<string> {
  await page.goto(`/m/${encodeURIComponent(merchantId)}/reconciliation`);
  await expect(page.getByRole("heading", { name: "Reconciliation" })).toBeVisible();
  await page.getByLabel("Source").selectOption("csv");
  await page.getByLabel("Period start (UTC, inclusive)").fill(applicationStart);
  await page.getByLabel("Period end (UTC, exclusive)").fill(applicationEnd);
  await page.getByLabel("Revision (optional for simulator)").fill(String(options.revision));
  await page.getByLabel("Statement identifier").fill(options.statementIdentifier);
  await page.getByLabel("Opening balance (pence)").fill("0");
  await page.getByLabel("Closing balance (pence)").fill(String(options.closing));
  const csvPath = join(process.cwd(), "test-results", `live-statement-${randomUUID()}.csv`);
  await mkdir(dirname(csvPath), { recursive: true });
  await writeFile(csvPath, options.csv, "utf8");
  await page.getByLabel("CSV file (UTF-8, 1 MiB maximum)").setInputFiles(csvPath);
  await page.getByRole("button", { name: "Preview statement" }).click();
  await expect(page.getByRole("heading", { name: "Preview is valid" })).toBeVisible();
  const statementNavigation = page.waitForURL(/\/reconciliation\/statements\//);
  await page.getByRole("button", { name: "Import this version" }).click();
  await statementNavigation;
  await expect(
    page.getByRole("heading", { name: new RegExp(options.statementIdentifier) }),
  ).toBeVisible();
  return new URL(page.url()).pathname.split("/").at(-1)!;
}

async function runReconciliationThroughScreen(page: Page): Promise<string> {
  await page.getByRole("button", { name: "Run reconciliation" }).click();
  const feedback = page.locator(".action-feedback[role='status']");
  await expect(feedback).toContainText("reconciliation run");
  const message = await feedback.innerText();
  const runId = message.match(/reconciliation run ([A-Za-z0-9_-]+) is/)?.[1];
  if (!runId) throw new Error("The reconciliation screen did not report a run identifier.");
  const runLink = page.getByRole("link", { name: runId, exact: true });
  await expect(runLink).toBeVisible();
  const runNavigation = page.waitForURL(/\/reconciliation\/runs\//);
  await runLink.click();
  await runNavigation;
  return runId;
}

async function readApiJson<T>(context: BrowserContext, path: string): Promise<T> {
  const response = await context.request.get(apiURL(path));
  if (response.status() !== 200) {
    const error = (await response.json().catch(() => null)) as { error?: { code?: string } } | null;
    throw new Error(
      `Live GET ${path} returned HTTP ${response.status()}${error?.error?.code ? ` (${error.error.code})` : ""}.`,
    );
  }
  return (await response.json()) as T;
}

async function freshRun(page: Page, context: BrowserContext): Promise<DemoRun> {
  return startRunFromDemoPage(page, context);
}

async function createCapture(
  context: BrowserContext,
  session: Session,
  merchantId: string,
  order: string,
) {
  const response = await context.request.post(
    apiURL(`/v1/merchants/${encodeURIComponent(merchantId)}/payments`),
    {
      data: {
        order_reference: order,
        amount_minor: 12500,
        currency: "GBP",
        payment_method: "sim_success",
      },
      headers: {
        origin: new URL(webURL).origin,
        "x-csrf-token": session.csrf_token,
        "idempotency-key": randomUUID(),
      },
    },
  );
  expect(response.status()).toBe(202);
  return (await response.json()) as { payment_id: string };
}

async function countMerchantRows(merchantId: string): Promise<Record<string, number>> {
  if (!/^[A-Za-z0-9_-]+$/.test(merchantId))
    throw new Error("The live merchant identifier was invalid.");
  const tables = [
    "payments",
    "operations",
    "refunds",
    "payouts",
    "reservations",
    "journals",
    "postings",
    "outbox_events",
    "statement_versions",
    "reconciliation_runs",
    "reconciliation_exceptions",
    "demo_runs",
  ];
  const fields = tables
    .map(
      (table) => `'${table}', (SELECT COUNT(*) FROM ${table} WHERE merchant_id = '${merchantId}')`,
    )
    .join(", ");
  const sql = `BEGIN TRANSACTION READ ONLY; SELECT json_build_object(${fields})::text; COMMIT;`;
  const output = execFileSync(
    "docker",
    [
      "compose",
      "exec",
      "-T",
      "db",
      "psql",
      "-U",
      "postgres",
      "-d",
      "ledgerflow",
      "-X",
      "-qAt",
      "-v",
      "ON_ERROR_STOP=1",
      "-c",
      sql,
    ],
    {
      cwd: repositoryRoot,
      encoding: "utf8",
      windowsHide: true,
      stdio: ["ignore", "pipe", "ignore"],
    },
  );
  const json = output.split(/\r?\n/).find((line) => line.startsWith("{"));
  if (!json) throw new Error("The read-only PostgreSQL row-count query returned no snapshot.");
  return JSON.parse(json) as Record<string, number>;
}

async function assertViewerMutationFamilies(
  context: BrowserContext,
  session: Session,
  merchantId: string,
): Promise<void> {
  const base = `/v1/merchants/${encodeURIComponent(merchantId)}`;
  const headers = {
    origin: new URL(webURL).origin,
    "x-csrf-token": session.csrf_token,
    "idempotency-key": randomUUID(),
  };
  const requests: Array<[string, string, object?]> = [
    [
      "POST",
      `${base}/payments`,
      {
        order_reference: `VIEW-${randomUUID()}`,
        amount_minor: 100,
        currency: "GBP",
        payment_method: "sim_success",
      },
    ],
    ["POST", `${base}/payments/${randomUUID()}/refunds`, { amount_minor: 1 }],
    ["POST", `${base}/payouts`, { amount_minor: 1 }],
    ["POST", `${base}/payouts/${randomUUID()}/approve`],
    ["POST", `${base}/payouts/${randomUUID()}/reject`, { reason: "test" }],
    [
      "POST",
      `${base}/statements/import`,
      { source: "simulator", period_start: applicationStart, period_end: applicationEnd },
    ],
    ["POST", `${base}/reconciliation-runs`, { statement_id: randomUUID() }],
    ["POST", `${base}/exceptions/${randomUUID()}/assign`, { user_id: randomUUID() }],
    ["POST", `${base}/exceptions/${randomUUID()}/notes`, { text: "test" }],
    [
      "POST",
      `${base}/exceptions/${randomUUID()}/resolve`,
      { reason: "test", evidence_run_id: randomUUID() },
    ],
    ["POST", `${base}/dead-letters/${randomUUID()}/redrive`, { reason: "test" }],
    ["POST", `${base}/members`, { username: `viewer-test-${randomUUID()}`, role: "viewer" }],
    ["POST", `${base}/api-keys`, { label: "test", scopes: ["read"] }],
    ["POST", "/v1/demo/runs", { scenario: "lost-response" }],
  ];
  for (const [method, path, data] of requests) {
    const response = await context.request.fetch(apiURL(path), { method, data, headers });
    expect(response.status(), `${method} ${path} must be forbidden`).toBe(403);
  }
}

test.beforeAll(() => {
  liveCredentials = readLiveCredentials();
});

test.describe.serial("live release proofs", () => {
  test("walkthrough completes all six steps with two signed-in people", async ({ browser }) => {
    // Six steps, two people, eight pictures and a recording. Each single wait keeps the 5 s default.
    test.setTimeout(60_000);
    let operatorContext = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    const reviewerContext = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    try {
      let operator = await login(operatorContext, "operator");
      const operatorPermissions = [
        ...new Set(operator.session.memberships.flatMap((membership) => membership.permissions)),
      ];
      expect(operatorPermissions, "The dashboard contract grants demo.run to operators.").toContain(
        "demo.run",
      );
      if (captureEvidence) {
        await operatorContext.close();
        operatorContext = await browser.newContext({
          baseURL: webURL,
          viewport: { width: 1440, height: 900 },
          recordVideo: { dir: join(process.cwd(), "test-results", "live-video") },
        });
        operator = await login(operatorContext, "operator");
      }
      const reviewer = await login(reviewerContext, "reviewer");
      const operatorPage = operator.page;
      const run = await startRunFromDemoPage(operatorPage, operatorContext);
      const runId = run.id;
      const merchantId = run.merchant_id;
      walkthroughRunId = runId;
      walkthroughMerchantId = merchantId;
      const demoPath = `/m/${encodeURIComponent(merchantId)}/demo?run=${encodeURIComponent(runId)}`;

      await clickDemoAdvance(
        operatorPage,
        runId,
        (item) => item.steps[0]?.status === "passed" && item.steps[1]?.status === "ready",
      );
      await operatorPage.getByRole("link", { name: "Payment detail" }).click();
      await expect(
        operatorPage.getByText("Do not submit another charge.", { exact: false }),
      ).toBeVisible();
      await expect(operatorPage.getByText("Unknown", { exact: true })).toBeVisible();
      unknownShownBeforeRetry = true;
      await expect(
        operatorPage.getByText("Requested amount", { exact: true }).locator(".."),
      ).toContainText("£125.00");
      await expect(operatorPage.getByText("Gross captured", { exact: true })).toHaveCount(0);
      await expect(operatorPage.getByText(/The processor confirmed 0 operations/)).toBeVisible();
      await captureScreenshot(operatorPage, "payment-unknown.png");
      await operatorPage.goto(demoPath);

      await clickDemoAdvance(
        operatorPage,
        runId,
        (item) => item.steps[1]?.status === "passed" && item.steps[2]?.status === "ready",
      );
      await clickDemoAdvance(
        operatorPage,
        runId,
        (item) => item.steps[2]?.status === "passed" && item.steps[3]?.status === "ready",
      );
      await expectDemoCheck(operatorPage, 3, "refundable amount after refund", "10000");
      await expectDemoCheck(operatorPage, 3, "merchant payable after refund", "9750");
      console.log("Live walkthrough: refund checks passed; opening refund detail.");
      await operatorPage.getByRole("link", { name: "Refund", exact: true }).click();
      console.log("Live walkthrough: refund detail opened.");
      await expect(operatorPage.getByText(/25\.00/).first()).toBeVisible();
      console.log("Live walkthrough: refund amount is visible.");
      await operatorPage.goto(demoPath);
      console.log("Live walkthrough: returned to demo lab.");

      await clickDemoAdvance(
        operatorPage,
        runId,
        (item) =>
          item.steps[3]?.status === "waiting" && item.next_action?.required_role === "reviewer",
      );
      await expectDemoCheck(operatorPage, 4, "incorrect statement difference in pence", "100");
      await captureScreenshot(operatorPage, "reconciliation-mismatch.png");

      const reviewerPage = reviewer.page;
      await reviewerPage.goto(demoPath);
      await expect(reviewerPage.getByRole("heading", { name: "Demo lab" })).toBeVisible();
      await waitForRun(
        reviewerPage,
        runId,
        (item) => item.next_action?.required_role === "reviewer",
      );
      await clickDemoAdvance(
        reviewerPage,
        runId,
        (item) => item.steps[3]?.status === "passed" && item.steps[4]?.status === "ready",
      );

      await operatorPage.goto(demoPath);
      await waitForRun(
        operatorPage,
        runId,
        (item) => item.next_action?.required_role === "operator",
      );
      await clickDemoAdvance(
        operatorPage,
        runId,
        (item) =>
          item.steps[4]?.status === "waiting" && item.next_action?.required_role === "reviewer",
      );
      await operatorPage.getByRole("link", { name: "Payout request", exact: true }).click();
      await expect(operatorPage.getByRole("heading", { name: "Payout decision" })).toBeVisible();
      await expect(operatorPage.getByText("Awaiting Approval")).toBeVisible();
      await expect(operatorPage.getByText("97.50").first()).toBeVisible();
      await captureScreenshot(operatorPage, "payout-approval.png");
      await operatorPage.goto(demoPath);
      await reviewerPage.goto(demoPath);
      await waitForRun(reviewerPage, runId, (item) => item.steps[4]?.status === "waiting");
      await clickDemoAdvance(
        reviewerPage,
        runId,
        (item) => item.steps[4]?.status === "passed" && item.steps[5]?.status === "ready",
      );
      await operatorPage.goto(demoPath);
      await waitForRun(
        operatorPage,
        runId,
        (item) => item.next_action?.required_role === "operator",
      );
      await clickDemoAdvance(operatorPage, runId, (item) => item.status === "passed");

      await expect(operatorPage.locator("#demo-step-6")).toContainText("Passed");
      const canonicalChecks: Array<[number, string, string]> = [
        [2, "independent provider capture count", "1"],
        [2, "capture journal count", "1"],
        [3, "refundable amount after refund", "10000"],
        [3, "merchant payable after refund", "9750"],
        [4, "incorrect statement difference in pence", "100"],
        [6, "capture_count", "1"],
        [6, "refund_count", "1"],
        [6, "payout_count", "1"],
        [6, "journal_count", "3"],
        [6, "posting_count", "7"],
        [6, "debit_turnover_minor", "24750"],
        [6, "credit_turnover_minor", "24750"],
        [6, "provider_clearing_minor", "250"],
        [6, "platform_fee_revenue_minor", "250"],
        [6, "merchant_payable_minor", "0"],
        [6, "active_reservations", "0"],
        [6, "final_statement_difference_minor", "0"],
        [6, "unbalanced_journals", "0"],
      ];
      for (const [step, name, actual] of canonicalChecks) {
        await expectDemoCheck(operatorPage, step, name, actual);
      }
      await expect(operatorPage.getByRole("heading", { name: "Run " + runId })).toBeVisible();
      await captureScreenshot(operatorPage, "demo-lab.png");
      if (captureEvidence) {
        const reconciliationRuns = await readApiJson<{ items: ReconciliationRun[] }>(
          operatorContext,
          `/v1/merchants/${encodeURIComponent(merchantId)}/reconciliation-runs`,
        );
        const cleanReconciliation = reconciliationRuns.items.find(
          (item) => item.status === "clean" && !item.superseded,
        );
        expect(cleanReconciliation).toBeDefined();
        await operatorPage.goto(
          `/m/${encodeURIComponent(merchantId)}/reconciliation/runs/${encodeURIComponent(cleanReconciliation!.id)}`,
        );
        await expect(
          operatorPage.getByRole("heading", { name: "Reconciliation run" }),
        ).toBeVisible();
        await expect(
          operatorPage.getByText("All material exceptions are cleared and this run is clean."),
        ).toBeVisible();
        await captureScreenshot(operatorPage, "reconciliation-clean.png");
        await operatorPage.goto(demoPath);
      }

      await operatorPage.goto(`/m/${encodeURIComponent(merchantId)}/overview`);
      const metricLabelsAndValues: Array<[string, string]> = [
        ["Gross captured", "Â£125.00"],
        ["Refunded", "-Â£25.00"],
        ["Fees earned", "Â£2.50"],
        ["Paid out", "-Â£97.50"],
        ["Merchant payable", "Â£0.00"],
        ["Reserved", "Â£0.00"],
        ["Processor clearing", "Â£2.50"],
        ["Platform fee revenue", "Â£2.50"],
      ];
      for (const [label, value] of metricLabelsAndValues) {
        await expect(operatorPage.getByText(label, { exact: true }).locator("..")).toContainText(
          value.match(/\d+\.\d{2}/)?.[0] ?? value,
        );
      }
      await operatorPage.goto(demoPath);

      const downloadWait = operatorPage.waitForEvent("download");
      await operatorPage.getByRole("link", { name: "Download sanitised evidence" }).click();
      const download = await downloadWait;
      const evidencePath = await download.path();
      if (!evidencePath) throw new Error("The live demo evidence bundle was unavailable.");
      const evidenceText = await readFile(evidencePath, "utf8");
      const evidence = JSON.parse(evidenceText) as {
        sanitization?: Record<string, unknown>;
        journals?: unknown[];
        statements?: unknown[];
      };
      expect(evidence.sanitization?.credentials_included).toBe(false);
      expect(evidence.sanitization?.session_tokens_included).toBe(false);
      expect(evidence.sanitization?.api_keys_included).toBe(false);
      expect(Array.isArray(evidence.journals)).toBe(true);
      expect(Array.isArray(evidence.statements)).toBe(true);
      expect(evidenceText.includes(requiredCredential("operator").password)).toBe(false);
      expect(evidenceText.includes(requiredCredential("reviewer").password)).toBe(false);

      const sql = readOnlyLedgerSnapshot(merchantId);
      expectCanonicalLedger(sql);
      const dashboard = await readApiJson<{
        flows: {
          gross_captured_minor: number;
          refunded_minor: number;
          fees_minor: number;
          paid_out_minor: number;
        };
        balances: {
          payable_minor: number;
          reserved_minor: number;
          available_minor: number;
          clearing_minor: number;
          revenue_minor: number;
        };
      }>(
        operatorContext,
        `/v1/merchants/${encodeURIComponent(merchantId)}/overview?from=${encodeURIComponent(applicationStart)}&to=${encodeURIComponent(applicationEnd)}`,
      );
      expect(dashboard.flows.gross_captured_minor).toBe(sql.capture_minor);
      expect(dashboard.flows.refunded_minor).toBe(sql.refund_minor);
      expect(dashboard.flows.paid_out_minor).toBe(sql.payout_minor);
      expect(dashboard.balances.payable_minor).toBe(sql.payable_minor);
      expect(dashboard.balances.reserved_minor).toBe(sql.reserved_minor);
      expect(dashboard.balances.available_minor).toBe(sql.available_minor);
      expect(dashboard.balances.clearing_minor).toBe(sql.clearing_minor);
      expect(dashboard.balances.revenue_minor).toBe(sql.revenue_minor);
      const paymentList = await readApiJson<{ items: Array<{ id: string }> }>(
        operatorContext,
        `/v1/merchants/${encodeURIComponent(merchantId)}/payments`,
      );
      walkthroughPaymentId = paymentList.items[0]?.id ?? "";
      expect(walkthroughPaymentId).not.toBe("");
      const payoutList = await readApiJson<{ items: Array<{ payout_id: string }> }>(
        operatorContext,
        `/v1/merchants/${encodeURIComponent(merchantId)}/payouts`,
      );
      walkthroughPayoutId = payoutList.items[0]?.payout_id ?? "";
      await operatorPage.goto(
        `/m/${encodeURIComponent(merchantId)}/payments/${encodeURIComponent(walkthroughPaymentId)}`,
      );
      await expect(operatorPage.getByRole("heading", { name: /WB-1042/ })).toBeVisible();
      const paymentEvidence = await readApiJson<{
        timeline: Array<{ title: string; type: string }>;
      }>(
        operatorContext,
        `/v1/merchants/${encodeURIComponent(merchantId)}/payments/${encodeURIComponent(walkthroughPaymentId)}`,
      );
      expect(
        paymentEvidence.timeline.filter((event) => event.title === "Payment request published."),
      ).toHaveLength(1);
      // The success arrives twice. Either the first delivery or the scheduler's lookup posts it.
      const titles = paymentEvidence.timeline.map((event) => event.title);
      expect(
        titles.filter((title) =>
          ["Provider callback received.", "Duplicate callback ignored."].includes(title),
        ),
      ).toHaveLength(2);
      expect(titles.filter((title) => title === "Stale callback ignored.")).toHaveLength(1);
      expect(titles).toContain("Processor request attempt 1.");
      expect(paymentEvidence.timeline.filter((event) => event.type === "journal")).toHaveLength(1);
      await expect(operatorPage.locator(".effect-panel")).toContainText(
        "Exactly 1 journal resulted.",
      );
      const journalIndex = paymentEvidence.timeline.findIndex((event) => event.type === "journal");
      await operatorPage
        .locator(".timeline li")
        .nth(journalIndex)
        .evaluate((element) => {
          element.scrollIntoView({ block: "center" });
        });
      await captureScreenshot(operatorPage, "payment-timeline.png");
    } finally {
      await reviewerContext.close();
      await operatorContext.close();
    }
  });

  test("walkthrough shows the unknown result before the retry", async ({ browser }) => {
    expect(unknownShownBeforeRetry).toBe(true);
    expect(walkthroughRunId).not.toBe("");
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const { page } = await login(context, "operator");
      const payment = await readApiJson<{
        timeline: Array<{ type: string; title: string; outcome?: string }>;
      }>(
        context,
        `/v1/merchants/${encodeURIComponent(walkthroughMerchantId)}/payments/${encodeURIComponent(walkthroughPaymentId)}`,
      );
      const unknownIndex = payment.timeline.findIndex(
        (item) => item.outcome === "waiting" || /unknown/i.test(item.title),
      );
      const retryIndex = payment.timeline.findIndex(
        (item, index) => index > unknownIndex && item.type === "publish",
      );
      expect(unknownIndex).toBeGreaterThanOrEqual(0);
      expect(retryIndex).toBeGreaterThan(unknownIndex);
      await page.goto(
        `/m/${encodeURIComponent(walkthroughMerchantId)}/payments/${encodeURIComponent(walkthroughPaymentId)}`,
      );
      await expect(page.getByRole("heading", { name: /WB-1042/ })).toBeVisible();
    } finally {
      await context.close();
    }
  });

  test("wrong statement shows plus 100 and blocks the payout", async ({ browser }) => {
    const context = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    try {
      const operator = await login(context, "operator");
      const run = await startRunFromDemoPage(operator.page, context);
      for (let step = 0; step < 3; step += 1) {
        await clickDemoAdvance(
          operator.page,
          run.id,
          (next) => next.steps[step]?.status === "passed",
        );
      }
      await clickDemoAdvance(
        operator.page,
        run.id,
        (next) =>
          next.steps[3]?.status === "waiting" && next.next_action?.required_role === "reviewer",
      );
      await expectDemoCheck(operator.page, 4, "incorrect statement difference in pence", "100");
      await expectDemoCheck(operator.page, 4, "payout blocked by material exception", "blocked");
      const balances = await readApiJson<{ payout_hold: { held: boolean } }>(
        context,
        `/v1/merchants/${encodeURIComponent(run.merchant_id)}/balances`,
      );
      expect(balances.payout_hold.held).toBe(true);
    } finally {
      await context.close();
    }
  });

  test("canonical numbers on screen match the ledger in the database", async ({ browser }) => {
    expect(walkthroughMerchantId).not.toBe("");
    const ledger = readOnlyLedgerSnapshot(walkthroughMerchantId);
    expectCanonicalLedger(ledger);
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const { page } = await login(context, "operator");
      await page.goto(`/m/${encodeURIComponent(walkthroughMerchantId)}/ledger`);
      await expect(page.locator("p.balance-check")).toContainText("Balanced");
      await expect(page.locator("p.balance-check")).toContainText("3 journals, 7 postings");
      await expect(page.locator("p.balance-check")).toContainText("247.50");
      await page.goto(`/m/${encodeURIComponent(walkthroughMerchantId)}/overview`);
      await expect(
        page.getByText("Processor clearing", { exact: true }).locator(".."),
      ).toContainText("2.50");
      await expect(
        page.getByText("Platform fee revenue", { exact: true }).locator(".."),
      ).toContainText("2.50");
    } finally {
      await context.close();
    }
  });

  test("operator cannot approve their own payout in the browser", async ({ browser }) => {
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const operator = await login(context, "operator");
      const payoutPage = operator.page;
      const response = await context.request.post(
        apiURL(
          `/v1/merchants/${encodeURIComponent(walkthroughMerchantId)}/payouts/${encodeURIComponent(walkthroughPayoutId)}/approve`,
        ),
        {
          headers: {
            origin: new URL(webURL).origin,
            "x-csrf-token": operator.session.csrf_token,
            "idempotency-key": randomUUID(),
          },
        },
      );
      expect(response.status()).toBe(403);
      await payoutPage.goto(
        `/m/${encodeURIComponent(walkthroughMerchantId)}/payouts/${encodeURIComponent(walkthroughPayoutId)}`,
      );
      await expect(payoutPage.getByRole("heading", { name: /Payout/ })).toBeVisible();
      await expect(
        payoutPage.getByText(/requester cannot approve|different authorised reviewer/i).first(),
      ).toBeVisible();
    } finally {
      await context.close();
    }
  });

  test("viewer session cannot mutate through the proxy", async ({ browser }) => {
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const viewer = await login(context, "viewer");
      const before = await countMerchantRows(liveCredentials.merchantId);
      await assertViewerMutationFamilies(context, viewer.session, liveCredentials.merchantId);
      expect(await countMerchantRows(liveCredentials.merchantId)).toEqual(before);
    } finally {
      await context.close();
    }
  });

  test("showcase session is read-only on the server", async ({ browser }) => {
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const page = await context.newPage();
      await page.goto("/login");
      await page.getByRole("button", { name: "Open read-only showcase" }).click();
      await expect(page).toHaveURL(/\/$/);
      const session = await readApiJson<Session>(context, "/v1/auth/me");
      expect(session.session_kind).toBe("showcase");
      const merchantId = session.memberships[0]?.merchant_id;
      expect(merchantId).toBeTruthy();
      await page.goto(`/m/${encodeURIComponent(merchantId!)}/payments`);
      await expect(page.getByRole("heading", { name: "Payments", exact: true })).toBeVisible();
      await assertViewerMutationFamilies(context, session, merchantId!);
    } finally {
      await context.close();
    }
  });

  test("detail page reload keeps the same record", async ({ browser }) => {
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const { page } = await login(context, "operator");
      const path = `/m/${encodeURIComponent(walkthroughMerchantId)}/payments/${encodeURIComponent(walkthroughPaymentId)}`;
      await page.goto(path);
      await expect(page.getByRole("heading", { name: /WB-1042/ })).toBeVisible();
      await page.reload();
      await expect(page.getByRole("heading", { name: /WB-1042/ })).toBeVisible();
      expect(new URL(page.url()).pathname).toBe(path);
    } finally {
      await context.close();
    }
  });

  test("timeline updates without a reload", async ({ browser }) => {
    const operatorContext = await browser.newContext({ baseURL: webURL });
    const otherContext = await browser.newContext({ baseURL: webURL });
    try {
      const operator = await login(operatorContext, "operator");
      const other = await login(otherContext, "operator", true);
      const run = await freshRun(operator.page, operatorContext);
      const payment = await createCapture(
        operatorContext,
        operator.session,
        run.merchant_id,
        `LIVE-${randomUUID().slice(0, 8)}`,
      );
      const paymentPath = `/v1/merchants/${encodeURIComponent(run.merchant_id)}/payments/${encodeURIComponent(payment.payment_id)}`;
      await waitForJsonStatus<{ status: string }>(operator.page, paymentPath, "succeeded");
      await operator.page.goto(
        `/m/${encodeURIComponent(run.merchant_id)}/payments/${encodeURIComponent(payment.payment_id)}`,
      );
      await expect(operator.page.getByRole("heading", { name: /LIVE-/ })).toBeVisible();
      const oldTimelineCount = await operator.page.locator(".timeline li").count();
      expect(oldTimelineCount).toBeGreaterThan(0);
      const response = await otherContext.request.post(apiURL(`${paymentPath}/refunds`), {
        data: { amount_minor: 2500 },
        headers: {
          origin: new URL(webURL).origin,
          "x-csrf-token": other.session.csrf_token,
          "idempotency-key": randomUUID(),
        },
      });
      expect(response.status()).toBe(202);
      await expect(operator.page.getByRole("heading", { name: "Payment timeline" })).toBeVisible();
      await expect
        .poll(() => operator.page.locator(".timeline li").count())
        .toBeGreaterThan(oldTimelineCount);
      expect(new URL(operator.page.url()).pathname).toContain(payment.payment_id);
    } finally {
      await otherContext.close();
      await operatorContext.close();
    }
  });

  test("screen keeps updating when the live connection is lost", async ({ browser }) => {
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const operator = await login(context, "operator");
      const run = await freshRun(operator.page, context);
      const page = operator.page;
      await page.route("**/events*", (route) => route.abort());
      await page.goto(`/m/${encodeURIComponent(run.merchant_id)}/payments`);
      await expect(page.locator(".live-state")).toContainText("Polling");
      const order = `POLL-${randomUUID().slice(0, 8)}`;
      await createCapture(context, operator.session, run.merchant_id, order);
      await expect(page.getByText(order, { exact: true })).toBeVisible({ timeout: 12_000 });
    } finally {
      await context.close();
    }
  });

  test("new merchant shows helpful empty states", async ({ browser }) => {
    const context = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    try {
      const operator = await login(context, "operator");
      const run = await freshRun(operator.page, context);
      for (const [section, heading, empty] of [
        ["overview", "Overview", "No movement"],
        ["payments", "Payments", "No records to show"],
        ["ledger", "Ledger", "No records to show"],
        ["payouts", "Payouts", "No records to show"],
        ["reconciliation", "Reconciliation", "No statements have been imported"],
        ["activity", "System activity", "No operation needs attention"],
        ["demo", "Demo lab", "No demo runs"],
        ["settings", "Settings", "API keys"],
      ]) {
        await operator.page.goto(`/m/${encodeURIComponent(run.merchant_id)}/${section}`);
        await expect(
          operator.page.getByRole("heading", { name: heading, exact: true }),
        ).toBeVisible();
        if (section !== "demo" && section !== "settings" && section !== "overview") {
          await expect(operator.page.getByText(empty, { exact: false }).first()).toBeVisible();
        }
      }
    } finally {
      await context.close();
    }
  });

  test("keyboard alone submits a payment", async ({ browser }) => {
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const operator = await login(context, "operator");
      const page = operator.page;
      const run = await freshRun(page, context);
      const merchantId = run.merchant_id;
      await page.goto(`/m/${encodeURIComponent(merchantId)}/payments`);
      await expect(page.getByRole("heading", { name: "Payments", exact: true })).toBeVisible();
      const focusLabel = () =>
        page.evaluate(() => {
          const element = document.activeElement;
          if (!(element instanceof HTMLElement)) return { label: "", outline: "none" };
          return {
            label:
              (element instanceof HTMLInputElement ||
              element instanceof HTMLSelectElement ||
              element instanceof HTMLTextAreaElement
                ? element.labels?.[0]?.textContent?.trim()
                : undefined) ??
              element.innerText ??
              element.getAttribute("aria-label") ??
              "",
            outline: `${getComputedStyle(element).outlineStyle} ${getComputedStyle(element).outlineWidth} ${getComputedStyle(element).outlineColor}`,
          };
        });
      async function tabTo(label: string) {
        for (let step = 0; step < 40; step += 1) {
          await page.keyboard.press("Tab");
          const focused = await focusLabel();
          expect(focused.outline, `Focused element: ${focused.label}`).toMatch(/^solid 3px/);
          if (focused.label.includes(label)) return;
        }
        throw new Error(`Keyboard focus did not reach ${label}.`);
      }
      await tabTo("Order reference");
      await expect(page.getByLabel("Order reference")).toBeFocused();
      await page.keyboard.type(`KEY-${randomUUID().slice(0, 8)}`);
      await tabTo("Amount (GBP)");
      await expect(page.getByLabel("Amount (GBP)")).toBeFocused();
      await page.keyboard.type("125.00");
      await tabTo("Simulator outcome");
      await tabTo("Review payment");
      await page.keyboard.press("Enter");
      await expect(page.getByRole("button", { name: "Confirm and submit" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Confirm and submit" })).toBeFocused();
      await page.keyboard.press("Space");
      await expect(page.locator(".action-feedback[role='status']")).toContainText(
        "Response status: HTTP 202",
      );
    } finally {
      await context.close();
    }
  });

  test("screens fit a 375 pixel wide window", async ({ browser }) => {
    const context = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 375, height: 812 },
    });
    try {
      const operator = await login(context, "operator");
      const run = await freshRun(operator.page, context);
      const page = operator.page;
      for (const section of [
        "overview",
        "payments",
        "ledger",
        "payouts",
        "reconciliation",
        "activity",
        "demo",
        "settings",
      ]) {
        await page.goto(`/m/${encodeURIComponent(run.merchant_id)}/${section}`);
        await expect(page.getByRole("button", { name: "Menu" })).toBeVisible();
        if (section === "overview") {
          await expect(page.getByText("Merchant payable", { exact: true })).toBeVisible();
          await captureScreenshot(page, "mobile-overview.png");
        }
        await page.getByRole("button", { name: "Menu" }).click();
        await expect(page.getByRole("link", { name: "Payments", exact: true })).toBeVisible();
        await page.getByRole("button", { name: "Close navigation" }).first().click();
        await expect(page.getByLabel("Main navigation")).not.toHaveClass(/drawer-open/);
        await expect(page.locator(".sidebar")).toHaveCSS("transform", /matrix\(1, 0, 0, 1, -315/);
        expect(
          await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
        ).toBe(true);
      }
      await createCapture(context, operator.session, run.merchant_id, "MOBILE-LONG-REFERENCE-2026");
      const payments = await readApiJson<{ items: Array<{ id: string }> }>(
        context,
        `/v1/merchants/${encodeURIComponent(run.merchant_id)}/payments`,
      );
      await page.goto(
        `/m/${encodeURIComponent(run.merchant_id)}/payments/${encodeURIComponent(payments.items[0]!.id)}`,
      );
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
      ).toBe(true);
    } finally {
      await context.close();
    }
  });

  test("no page logs an error or requests an external host", async ({ browser }) => {
    const context = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    const errors: string[] = [];
    const externalHosts = new Set<string>();
    try {
      const operator = await login(context, "operator");
      const run = await freshRun(operator.page, context);
      operator.page.on("console", (message) => {
        if (message.type() === "error") errors.push(message.text());
      });
      operator.page.on("pageerror", (error) => errors.push(error.message));
      operator.page.on("request", (request) => {
        const url = new URL(request.url());
        if (url.host !== new URL(webURL).host) externalHosts.add(url.host);
      });
      const screenshotMerchantId = walkthroughMerchantId || run.merchant_id;
      const sections = [
        "overview",
        "payments",
        "ledger",
        "payouts",
        "reconciliation",
        "activity",
        "demo",
        "settings",
      ] as const;
      for (const section of sections) {
        await operator.page.goto(`/m/${encodeURIComponent(screenshotMerchantId)}/${section}`);
        await expect(operator.page.locator("main")).toBeVisible();
        if (section === "payments") {
          await expect(
            operator.page.getByRole("table", { name: "Payments" }).getByRole("row").nth(1),
          ).not.toContainText(/Loading records/);
        } else if (section === "payouts") {
          await expect(operator.page.getByText(/As of \d/)).toBeVisible();
          await expect(
            operator.page
              .getByRole("table", { name: "Payout request history" })
              .getByRole("row")
              .nth(1),
          ).not.toContainText(/Loading records/);
        } else if (section === "reconciliation") {
          await expect(
            operator.page
              .getByRole("table", { name: "Imported statement versions" })
              .getByRole("row")
              .nth(1),
          ).not.toContainText(/Loading records/);
        } else if (section === "activity") {
          await expect(
            operator.page.getByRole("heading", { name: "Relay and operation health" }),
          ).toBeVisible();
          await expect(
            operator.page
              .getByRole("table", { name: "Dead letter records" })
              .getByRole("row")
              .nth(1),
          ).not.toContainText(/Loading records/);
        } else if (section === "demo") {
          await expect(
            operator.page.getByRole("table", { name: "Demo runs" }).getByRole("row").nth(1),
          ).not.toContainText(/Loading records/);
        } else if (section === "settings") {
          await expect(
            operator.page.getByRole("table", { name: "Merchant members" }).getByRole("row").nth(1),
          ).not.toContainText(/Loading records/);
        }
        const screenshotName = {
          overview: "overview.png",
          payments: "payments.png",
          ledger: "ledger.png",
          payouts: "payout-approval.png",
          reconciliation: "reconciliation-clean.png",
          activity: "activity.png",
          demo: "demo-lab.png",
          settings: "settings.png",
        }[section];
        if (section !== "payouts" && section !== "reconciliation")
          await captureScreenshot(operator.page, screenshotName);
      }
      expect(errors).toEqual([]);
      expect([...externalHosts]).toEqual([]);
    } finally {
      await context.close();
    }
  });

  test("ordinary screens complete payment, refund, statement, exception and payout", async ({
    browser,
  }) => {
    test.setTimeout(60_000);
    const operatorContext = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    const reviewerContext = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    const viewerContext = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    const ownerContext = await browser.newContext({
      baseURL: webURL,
      viewport: { width: 1440, height: 900 },
    });
    try {
      const operator = await login(operatorContext, "operator");
      const reviewer = await login(reviewerContext, "reviewer");
      const viewer = await login(viewerContext, "viewer");
      const owner = await login(ownerContext, "owner");
      expect(operator.session.user.id).not.toBe(reviewer.session.user.id);
      const reviewerPermissions = [
        ...new Set(reviewer.session.memberships.flatMap((membership) => membership.permissions)),
      ];
      expect(
        reviewerPermissions,
        "The dashboard contract grants exception resolution to reviewers.",
      ).toContain("exceptions.resolve");
      expect(
        reviewerPermissions,
        "The dashboard contract grants payout decisions to reviewers.",
      ).toContain("payouts.decide");
      const baseMerchantId = liveCredentials.merchantId;

      const unauthorized = await viewerContext.request.post(
        apiURL(`/v1/merchants/${encodeURIComponent(baseMerchantId)}/payments`),
        {
          data: {
            order_reference: `WB-VIEWER-${randomUUID().slice(0, 8)}`,
            amount_minor: 12_500,
            currency: "GBP",
            payment_method: "sim_success",
          },
          headers: {
            origin: new URL(webURL).origin,
            "x-csrf-token": viewer.session.csrf_token,
            "idempotency-key": randomUUID(),
          },
        },
      );
      expect(unauthorized.status()).toBe(403);

      const run = await submitDemoRunForManualJourney(ownerContext, owner.session);
      const merchantId = run.merchant_id;
      const refreshedReviewer = await readApiJson<Session>(reviewerContext, "/v1/auth/me");
      expect(
        refreshedReviewer.memberships.some((membership) => membership.merchant_id === merchantId),
      ).toBe(true);
      const orderReference = `WB-MANUAL-${randomUUID().slice(0, 8)}`;
      const operatorPage = operator.page;
      await operatorPage.goto(`/m/${encodeURIComponent(merchantId)}/payments`);
      await expect(
        operatorPage.getByRole("heading", { name: "Payments", exact: true }),
      ).toBeVisible();
      await operatorPage.getByLabel("Order reference").fill(orderReference);
      await operatorPage.getByLabel("Amount (GBP)").fill("125.00");
      await operatorPage.getByRole("button", { name: "Review payment" }).click();
      await operatorPage.getByRole("button", { name: "Confirm and submit" }).click();
      await expect(operatorPage.locator(".action-feedback[role='status']")).toContainText(
        "HTTP 202",
      );
      await operatorPage.getByRole("link", { name: "Open payment" }).click();
      await expect(
        operatorPage.getByRole("heading", { name: new RegExp(orderReference) }),
      ).toBeVisible();
      const paymentId = new URL(operatorPage.url()).pathname.split("/").at(-1)!;
      const paymentPath = `/v1/merchants/${encodeURIComponent(merchantId)}/payments/${encodeURIComponent(paymentId)}`;
      await waitForJsonStatus<{ status: string }>(operatorPage, paymentPath, "succeeded");

      await operatorPage.getByLabel("Partial refund amount (GBP)").fill("25.00");
      await expect(operatorPage.getByText("Remaining refundable:")).toBeVisible();
      await operatorPage.getByRole("button", { name: "Review refund" }).click();
      await operatorPage.getByRole("button", { name: "Confirm refund" }).click();
      await expect(operatorPage.locator(".action-feedback[role='status']")).toContainText(
        "HTTP 202",
      );
      await waitForSuccessfulRefund(operatorPage, paymentPath);
      const payment = await readApiJson<{
        provider_reference: string;
        refunds: Array<{ refund_id: string; provider_reference?: string; status: string }>;
      }>(operatorContext, paymentPath);
      const refund = payment.refunds.find((item) => item.status === "succeeded");
      if (!refund?.provider_reference)
        throw new Error("The live refund reference was unavailable.");

      const effectiveAt = new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
      const statementIdentifier = `manual-${randomUUID().slice(0, 8)}`;
      const wrongCsv = [
        "line_id,operation_reference,kind,amount_minor,currency,effective_at",
        `L1,${payment.provider_reference},capture,12500,GBP,${effectiveAt}`,
        `L2,${refund.provider_reference},refund,-2400,GBP,${effectiveAt}`,
        "",
      ].join("\n");
      const wrongStatementId = await importCsvThroughScreen(operatorPage, merchantId, {
        revision: 1,
        closing: 10_100,
        csv: wrongCsv,
        statementIdentifier,
      });
      const wrongRunId = await runReconciliationThroughScreen(operatorPage);
      await waitForJsonStatus<{ status: string }>(
        operatorPage,
        `/v1/merchants/${encodeURIComponent(merchantId)}/reconciliation-runs/${encodeURIComponent(wrongRunId)}`,
        "exceptions",
      );
      await expect(
        operatorPage
          .getByRole("region", { name: "Provider and application movements" })
          .getByText(/\+.*1\.00/),
      ).toBeVisible();
      await captureScreenshot(operatorPage, "reconciliation-mismatch.png");

      await operatorPage.goto(`/m/${encodeURIComponent(merchantId)}/payouts`);
      await expect(operatorPage.getByText("New payouts are blocked.")).toBeVisible();

      const exceptionListPath = `/m/${encodeURIComponent(merchantId)}/reconciliation?exception_status=open`;
      await operatorPage.goto(exceptionListPath);
      const exceptionLink = operatorPage.locator('a[href*="/reconciliation/exceptions/"]').first();
      await expect(exceptionLink).toBeVisible();
      const exceptionNavigation = operatorPage.waitForURL(/\/reconciliation\/exceptions\//);
      await exceptionLink.click();
      await exceptionNavigation;
      const exceptionPath = new URL(operatorPage.url()).pathname;
      const exceptionId = exceptionPath.split("/").at(-1)!;

      const correctedCsv = [
        "line_id,operation_reference,kind,amount_minor,currency,effective_at",
        `L1,${payment.provider_reference},capture,12500,GBP,${effectiveAt}`,
        `L2,${refund.provider_reference},refund,-2500,GBP,${effectiveAt}`,
        "",
      ].join("\n");
      const correctedStatementId = await importCsvThroughScreen(operatorPage, merchantId, {
        revision: 2,
        closing: 10_000,
        csv: correctedCsv,
        statementIdentifier,
      });
      expect(correctedStatementId).not.toBe(wrongStatementId);
      const correctedRunId = await runReconciliationThroughScreen(operatorPage);
      await waitForJsonStatus<{ status: string }>(
        operatorPage,
        `/v1/merchants/${encodeURIComponent(merchantId)}/reconciliation-runs/${encodeURIComponent(correctedRunId)}`,
        "clean",
      );

      const exceptionEvidence = await readApiJson<{
        evidence_run_id?: string;
        can_resolve: boolean;
        resolve_blocked_reason?: string;
      }>(
        reviewerContext,
        `/v1/merchants/${encodeURIComponent(merchantId)}/exceptions/${encodeURIComponent(exceptionId)}`,
      );
      expect(exceptionEvidence.evidence_run_id).toBe(correctedRunId);
      expect(exceptionEvidence.can_resolve).toBe(true);

      const reviewerPage = reviewer.page;
      await reviewerPage.goto(exceptionPath);
      await expect(
        reviewerPage.getByRole("heading", { name: "Reconciliation exception" }),
      ).toBeVisible();
      await expect(
        reviewerPage.getByRole("button", { name: "Resolve with evidence" }),
      ).toBeVisible();
      await reviewerPage
        .getByLabel("Resolution reason")
        .fill("The corrected provider revision matches the posted refund.");
      await reviewerPage.getByRole("button", { name: "Resolve with evidence" }).click();
      await expect(reviewerPage.getByRole("status")).toContainText(
        "Exception resolved with the proving run",
      );

      await operatorPage.goto(`/m/${encodeURIComponent(merchantId)}/payouts`);
      await operatorPage.getByLabel("Amount (GBP)").fill("97.50");
      await operatorPage.getByRole("button", { name: "Review payout request" }).click();
      await operatorPage.getByRole("button", { name: "Confirm request" }).click();
      await expect(operatorPage.locator(".action-feedback[role='status']")).toContainText(
        "HTTP 202",
      );
      const payoutNavigation = operatorPage.waitForURL(/\/payouts\/[^/]+$/);
      await operatorPage.locator(".action-feedback[role='status'] a").click();
      await payoutNavigation;
      const payoutId = new URL(operatorPage.url()).pathname.split("/").at(-1)!;
      const payoutPath = `/v1/merchants/${encodeURIComponent(merchantId)}/payouts/${encodeURIComponent(payoutId)}`;
      const payoutForReviewer = await readApiJson<{
        requested_by: { id: string };
        can_decide: boolean;
        decide_blocked_reason?: string;
      }>(reviewerContext, payoutPath);
      expect(payoutForReviewer.requested_by.id).not.toBe(reviewer.session.user.id);
      expect(payoutForReviewer.can_decide).toBe(true);

      await reviewerPage.goto(
        `/m/${encodeURIComponent(merchantId)}/payouts/${encodeURIComponent(payoutId)}`,
      );
      const approvalReview = reviewerPage.getByRole("button", { name: "Review approval" });
      await expect(approvalReview).toBeEnabled();
      await approvalReview.click();
      await reviewerPage.getByRole("button", { name: "Confirm approval" }).click();
      await expect(reviewerPage.locator(".action-feedback[role='status']")).toContainText(
        "HTTP 200",
      );
      await waitForJsonStatus<{ status: string }>(reviewerPage, payoutPath, "succeeded");
      const payout = await readApiJson<{ provider_reference?: string }>(
        reviewerContext,
        payoutPath,
      );
      if (!payout.provider_reference) throw new Error("The live payout reference was unavailable.");

      const finalCsv = [
        "line_id,operation_reference,kind,amount_minor,currency,effective_at",
        `L1,${payment.provider_reference},capture,12500,GBP,${effectiveAt}`,
        `L2,${refund.provider_reference},refund,-2500,GBP,${effectiveAt}`,
        `L3,${payout.provider_reference},payout,-9750,GBP,${effectiveAt}`,
        "",
      ].join("\n");
      await importCsvThroughScreen(operatorPage, merchantId, {
        revision: 3,
        closing: 250,
        csv: finalCsv,
        statementIdentifier,
      });
      const finalRunId = await runReconciliationThroughScreen(operatorPage);
      await waitForJsonStatus<{ status: string }>(
        operatorPage,
        `/v1/merchants/${encodeURIComponent(merchantId)}/reconciliation-runs/${encodeURIComponent(finalRunId)}`,
        "clean",
      );

      await operatorPage.goto(`/m/${encodeURIComponent(merchantId)}/overview`);
      await expect(operatorPage.getByRole("heading", { name: "Overview" })).toBeVisible();
      const dashboard = await readApiJson<{
        flows: {
          gross_captured_minor: number;
          refunded_minor: number;
          fees_minor: number;
          paid_out_minor: number;
        };
        balances: {
          payable_minor: number;
          reserved_minor: number;
          available_minor: number;
          clearing_minor: number;
          revenue_minor: number;
        };
      }>(
        operatorContext,
        `/v1/merchants/${encodeURIComponent(merchantId)}/overview?from=${encodeURIComponent(applicationStart)}&to=${encodeURIComponent(applicationEnd)}`,
      );
      const ledger = readOnlyLedgerSnapshot(merchantId);
      expectCanonicalLedger(ledger);
      expect(dashboard.flows.gross_captured_minor).toBe(ledger.capture_minor);
      expect(dashboard.flows.refunded_minor).toBe(ledger.refund_minor);
      expect(dashboard.flows.paid_out_minor).toBe(ledger.payout_minor);
      expect(dashboard.balances.payable_minor).toBe(ledger.payable_minor);
      expect(dashboard.balances.reserved_minor).toBe(ledger.reserved_minor);
      expect(dashboard.balances.available_minor).toBe(ledger.available_minor);
      expect(dashboard.balances.clearing_minor).toBe(ledger.clearing_minor);
      expect(dashboard.balances.revenue_minor).toBe(ledger.revenue_minor);
      await expect(
        operatorPage.getByText("Gross captured", { exact: true }).locator(".."),
      ).toContainText("125.00");
      await expect(operatorPage.getByText("Refunded", { exact: true }).locator("..")).toContainText(
        "25.00",
      );
      await expect(operatorPage.getByText("Paid out", { exact: true }).locator("..")).toContainText(
        "97.50",
      );
      await captureScreenshot(operatorPage, "overview.png");

      await operatorPage.goto(`/m/${encodeURIComponent(merchantId)}/ledger`);
      const trialBalance = operatorPage.locator("p.balance-check");
      await expect(trialBalance).toContainText("Balanced");
      await expect(trialBalance).toContainText("247.50");
      await expect(trialBalance).toContainText("3 journals, 7 postings");
      await captureScreenshot(operatorPage, "ledger.png");
    } finally {
      await viewerContext.close();
      await ownerContext.close();
      await reviewerContext.close();
      await operatorContext.close();
    }
  });

  test("revoked session returns to sign-in", async ({ browser }) => {
    const context = await browser.newContext({ baseURL: webURL });
    try {
      const signed = await login(context, "operator");
      const secondPage = await context.newPage();
      await secondPage.goto(`/m/${encodeURIComponent(liveCredentials.merchantId)}/overview`);
      await signed.page.goto(`/m/${encodeURIComponent(liveCredentials.merchantId)}/overview`);
      await signed.page
        .getByRole("button", { name: liveCredentials.users.operator.username })
        .click();
      await signed.page.getByRole("button", { name: "Sign out" }).click();
      await expect(secondPage).toHaveURL(/\/login/);
      await expect(secondPage.getByRole("heading", { name: "Sign in" })).toBeVisible();
    } finally {
      await context.close();
    }
  });
});

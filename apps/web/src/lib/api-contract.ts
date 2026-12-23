import type { components } from "./openapi";
import type * as ui from "./api-types";

// Compile-time only: fails `npm run typecheck` when a screen reads a field that the API does not send,
// or reads it with another type. openapi.d.ts comes from contracts/openapi.json (`npm run api:types`).

/** The screens read null as "absent". */
type Read<T> = T extends null
  ? undefined
  : T extends (infer Item)[]
    ? Read<Item>[]
    : T extends object
      ? { [Key in keyof T]: Read<T[Key]> }
      : T;
type Served = { [Name in keyof components["schemas"]]: Read<components["schemas"][Name]> };

export function apiContract(api: Served) {
  return [
    api.SessionView satisfies ui.Session,
    api.OverviewView satisfies ui.Overview,
    api.PaymentPageView satisfies ui.Page<ui.PaymentSummary>,
    api.PaymentDetailView satisfies ui.PaymentDetail,
    api.RefundPageView satisfies ui.Page<ui.Refund>,
    api.RefundView satisfies ui.Refund,
    api.PayoutPageView satisfies ui.Page<ui.Payout>,
    api.PayoutView satisfies ui.Payout,
    api.BalanceContract satisfies ui.Balances,
    api.AccountList satisfies { as_of: string; items: ui.Account[] },
    api.AccountPostingPage satisfies ui.Page<ui.Posting>,
    api.JournalPageView satisfies ui.Page<ui.JournalSummary>,
    api.JournalDetailView satisfies ui.Journal,
    api.TrialBalanceView satisfies ui.TrialBalance,
    api.StatementPage satisfies ui.Page<ui.Statement>,
    api.StatementView satisfies ui.Statement,
    api.StatementImportResult satisfies ui.ImportJob,
    api.StatementDryRun satisfies ui.StatementPreview,
    api.StatementLinePage satisfies ui.Page<ui.StatementLine>,
    api.StatementCompare satisfies ui.ReconciliationComparison,
    api.ReconciliationRunPage satisfies ui.Page<ui.ReconciliationRun>,
    api.ReconciliationRunView satisfies ui.ReconciliationRun,
    api.ReconciliationMatchPage satisfies ui.Page<ui.ReconciliationMatch>,
    api.ReconciliationExceptionPage satisfies ui.Page<ui.ReconciliationException>,
    api.ReconciliationExceptionView satisfies ui.ReconciliationException,
    api.ActivityView satisfies ui.Activity,
    api.DeadLetterPageV2 satisfies ui.Page<ui.DeadLetter>,
    api.MemberPage satisfies ui.Page<ui.Member>,
    api.ApiKeyPage satisfies ui.Page<ui.ApiKey>,
    api.ApiKeyResult satisfies ui.ApiKey,
    api.AuditPage satisfies ui.Page<ui.AuditRecord>,
    api.DemoRunPage satisfies ui.Page<ui.DemoRun>,
    api.DemoRunView satisfies ui.DemoRun,
  ];
}

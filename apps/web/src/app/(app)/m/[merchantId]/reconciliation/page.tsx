"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback } from "react";
import { ErrorMessage, PageHeading, UtcTime } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ReconciliationExceptions } from "@/components/ops/reconciliation-exceptions";
import { ReconciliationImport } from "@/components/ops/reconciliation-import";
import { StatementVersions } from "@/components/ops/reconciliation-statements";
import { useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Balances } from "@/lib/api-types";

export default function ReconciliationPage() {
  const { merchant } = useSessionContext();
  const router = useRouter();
  const { status, revision } = useLiveStatus();
  const balances = useLiveApiData<Balances>(
    merchant ? merchantPath(merchant.merchant_id, "balances") : null,
    revision,
  );
  const openStatement = useCallback(
    (statementId: string, existing: boolean) => {
      router.push(
        `/m/${merchant?.merchant_id}/reconciliation/statements/${encodeURIComponent(statementId)}${existing ? "?existing=true" : ""}`,
      );
    },
    [merchant?.merchant_id, router],
  );

  return (
    <>
      <PageHeading
        title="Reconciliation"
        subtitle="Compare immutable processor statements with movements posted to the application ledger."
      />
      <p className="data-as-of">
        Updates: <strong>{status}</strong>
        {balances.data ? (
          <>
            {" "}
            · Balances as of <UtcTime value={balances.data.as_of} />
          </>
        ) : null}
      </p>
      {balances.data?.payout_hold.held ? (
        <p className="notice-warning">
          <strong>New payouts are blocked.</strong>{" "}
          {balances.data.payout_hold.reason ??
            "An unresolved material reconciliation exception must be resolved first."}{" "}
          <Link className="text-link" href={`/m/${merchant?.merchant_id}/payouts`}>
            Review payout requests
          </Link>
        </p>
      ) : null}
      <ErrorMessage error={balances.error} title="Payout hold status unavailable" />
      <div className="ops-grid">
        <StatementVersions />
        <ReconciliationImport onImported={openStatement} />
      </div>
      <section className="dashboard-section" id="exceptions">
        <ReconciliationExceptions />
      </section>
    </>
  );
}

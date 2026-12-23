"use client";

import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import { useState } from "react";
import { ErrorMessage, PageHeading, UtcTime } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import { Button, DataTable, DisabledReason, Money, StatusBadge } from "@/components/ui";
import type { Page, Statement, StatementLine } from "@/lib/api-types";

export default function StatementPage() {
  const params = useParams<{ merchantId: string; id: string }>();
  const searchParams = useSearchParams();
  const { merchant, csrfToken, session, hasPermission } = useSessionContext();
  const { revision } = useLiveStatus();
  const [refresh, setRefresh] = useState(0);
  const [message, setMessage] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const intent = useIntentKey();
  const statementPath = merchant
    ? merchantPath(merchant.merchant_id, `statements/${encodeURIComponent(params.id)}`)
    : null;
  const statement = useLiveApiData<Statement>(statementPath, revision + refresh);
  const linesPath = merchant
    ? merchantPath(merchant.merchant_id, `statements/${encodeURIComponent(params.id)}/lines`)
    : null;
  const lines = useLiveApiData<Page<StatementLine>>(linesPath, revision + refresh);
  const writable = session.session_kind === "standard" && hasPermission("statements.import");

  async function runReconciliation() {
    if (!merchant || !statement.data || !writable) return;
    setError(null);
    setMessage("");
    try {
      const result = await apiRequestWithMeta<{
        run_id: string;
        status: string;
        existing: boolean;
      }>(merchantPath(merchant.merchant_id, "reconciliation-runs"), {
        method: "POST",
        body: { statement_id: statement.data.id },
        csrfToken,
        intent: intent.getIntent(),
      });
      setMessage(
        `HTTP ${result.status}: reconciliation run ${result.data.run_id} is ${result.data.status}${result.data.existing ? " (nothing changed; showing the existing run)" : ""}.`,
      );
      setRefresh((value) => value + 1);
    } catch (caught) {
      setError(
        caught instanceof ApiError
          ? caught
          : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
      );
    }
  }

  const current = statement.data;
  return (
    <>
      <PageHeading
        title={current ? `Statement ${current.statement_identifier}` : "Statement version"}
        subtitle="A statement revision is immutable; corrected content is imported as a new version."
      />
      <ErrorMessage error={statement.error} title="Statement unavailable" />
      {statement.loading && !current ? <p role="status">Loading statement…</p> : null}
      {current ? (
        <>
          {searchParams.get("existing") === "true" ? (
            <p className="balance-check" role="status">
              This statement content was already imported. Opened the existing immutable statement.
            </p>
          ) : null}
          <section className="dashboard-section">
            <div className="section-heading">
              <h2>Version details</h2>
              <StatusBadge status={current.status} />
            </div>
            <dl className="detail-grid">
              <div>
                <dt>Revision</dt>
                <dd>{current.revision}</dd>
              </div>
              <div>
                <dt>Source</dt>
                <dd>{current.source}</dd>
              </div>
              <div>
                <dt>Coverage</dt>
                <dd>
                  <UtcTime value={current.period_start} /> to <UtcTime value={current.period_end} />
                </dd>
              </div>
              <div>
                <dt>Opening balance</dt>
                <dd>
                  <Money minor={current.opening_balance_minor} />
                </dd>
              </div>
              <div>
                <dt>Closing balance</dt>
                <dd>
                  <Money minor={current.closing_balance_minor} />
                </dd>
              </div>
              <div>
                <dt>Lines</dt>
                <dd>{current.line_count}</dd>
              </div>
              <div>
                <dt>Imported by</dt>
                <dd>{current.imported_by.name}</dd>
              </div>
              <div>
                <dt>Imported at</dt>
                <dd>
                  <UtcTime value={current.created_at} />
                </dd>
              </div>
              <div>
                <dt>Checksum</dt>
                <dd>
                  <code className="wrap-id">{current.checksum}</code>
                </dd>
              </div>
              {current.superseded_by ? (
                <div>
                  <dt>Superseded by</dt>
                  <dd>
                    <Link
                      className="text-link"
                      href={`/m/${merchant?.merchant_id}/reconciliation/statements/${encodeURIComponent(current.superseded_by)}`}
                    >
                      {current.superseded_by}
                    </Link>
                  </dd>
                </div>
              ) : null}
            </dl>
          </section>
          <section className="dashboard-section">
            <h2>Reconciliation run</h2>
            {current.latest_run_id ? (
              <p>
                Latest run:{" "}
                <Link
                  className="text-link"
                  href={`/m/${merchant?.merchant_id}/reconciliation/runs/${encodeURIComponent(current.latest_run_id)}`}
                >
                  {current.latest_run_id}
                </Link>
              </p>
            ) : (
              <p>No reconciliation run has been started for this version.</p>
            )}
            {!writable ? (
              <DisabledReason
                reason={
                  session.session_kind === "showcase"
                    ? "Read-only showcase sessions cannot start reconciliation runs."
                    : "Your session does not have permission to import statements or start a run."
                }
              />
            ) : null}
            {writable ? (
              <Button type="button" onClick={runReconciliation}>
                Run reconciliation
              </Button>
            ) : null}
            {error ? (
              <p className="error-state" role="alert">
                HTTP {error.status}: {error.message}
              </p>
            ) : null}
            {message ? (
              <p className="action-feedback" role="status">
                {message}
              </p>
            ) : null}
          </section>
          <section className="dashboard-section">
            <h2>Provider source lines</h2>
            <ErrorMessage error={lines.error} title="Statement lines unavailable" />
            <DataTable
              caption="Statement lines"
              rows={lines.data?.items ?? []}
              loading={lines.loading}
              error={lines.error?.message}
              columns={[
                { key: "row", title: "Row", numeric: true, render: (line) => line.row },
                { key: "line", title: "Line ID", render: (line) => line.line_id },
                {
                  key: "reference",
                  title: "Operation reference",
                  render: (line) => <code className="wrap-id">{line.operation_reference}</code>,
                },
                { key: "kind", title: "Kind", render: (line) => line.kind },
                {
                  key: "amount",
                  title: "Signed movement",
                  numeric: true,
                  render: (line) => <Money minor={line.amount_minor} signed />,
                },
                {
                  key: "effective",
                  title: "Provider effective time",
                  render: (line) => <UtcTime value={line.effective_at} />,
                },
              ]}
            />
          </section>
        </>
      ) : null}
    </>
  );
}

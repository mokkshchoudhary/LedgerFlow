"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useMemo } from "react";
import { ErrorMessage, PageHeading } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ReconciliationRunSummary } from "@/components/ops/reconciliation-run-summary";
import { DataTable, displayLabel, Money } from "@/components/ui";
import { useAddressQuery, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Page, ReconciliationMatch, ReconciliationRun } from "@/lib/api-types";

const reasonKeys = [
  "exact",
  "amount_mismatch",
  "missing_at_provider",
  "missing_locally",
  "duplicate",
  "timing_pending",
  "conflicting_identity",
] as const;

export default function ReconciliationRunPage() {
  const params = useParams<{ merchantId: string; id: string }>();
  const { merchant } = useSessionContext();
  const { revision } = useLiveStatus();
  const { params: query, update } = useAddressQuery();
  const reason = query.get("reason") ?? "";
  const runPath = merchant
    ? merchantPath(merchant.merchant_id, `reconciliation-runs/${encodeURIComponent(params.id)}`)
    : null;
  const run = useLiveApiData<ReconciliationRun>(runPath, revision);
  const matchesPath = useMemo(() => {
    if (!merchant) return null;
    const search = new URLSearchParams();
    if (reason) search.set("reason", reason);
    return `${merchantPath(merchant.merchant_id, `reconciliation-runs/${encodeURIComponent(params.id)}/matches`)}${search.size ? `?${search}` : ""}`;
  }, [merchant, params.id, reason]);
  const matches = useLiveApiData<Page<ReconciliationMatch>>(matchesPath, revision);
  const current = run.data;

  return (
    <>
      <PageHeading
        title="Reconciliation run"
        subtitle="Provider source movements are compared with independently posted ledger movements."
      />
      <ErrorMessage error={run.error} title="Run unavailable" />
      {run.loading && !current ? <p role="status">Loading reconciliation run…</p> : null}
      {current ? (
        <>
          {merchant ? (
            <ReconciliationRunSummary run={current} merchantId={merchant.merchant_id} />
          ) : null}
          <section className="dashboard-section">
            <h2>Counts by reason</h2>
            <div className="metric-grid metric-grid-small">
              {reasonKeys.map((key) => (
                <Link className="metric-link" key={key} href={`?reason=${key}`}>
                  <span className="metric-label">{displayLabel(key)}</span>
                  <strong className="count-value">{current.counts[key]}</strong>
                </Link>
              ))}
            </div>
            <label className="field filter-inline" htmlFor="match-reason">
              <span>Filter matches by reason</span>
              <select
                id="match-reason"
                value={reason}
                onChange={(event) => update({ reason: event.target.value || null })}
              >
                <option value="">All reasons</option>
                {reasonKeys.map((key) => (
                  <option key={key} value={key}>
                    {displayLabel(key)}
                  </option>
                ))}
              </select>
            </label>
            <ErrorMessage error={matches.error} title="Matches unavailable" />
            <DataTable
              caption="Provider and application movements"
              rows={matches.data?.items ?? []}
              loading={matches.loading}
              error={matches.error?.message}
              empty="No movement matches for this filter."
              columns={[
                {
                  key: "reference",
                  title: "Operation reference",
                  render: (item) => <code className="wrap-id">{item.operation_reference}</code>,
                },
                { key: "kind", title: "Kind", render: (item) => displayLabel(item.kind) },
                {
                  key: "provider",
                  title: "Provider value",
                  numeric: true,
                  render: (item) =>
                    item.provider_amount_minor === undefined ? (
                      "Missing"
                    ) : (
                      <Money minor={item.provider_amount_minor} signed />
                    ),
                },
                {
                  key: "application",
                  title: "Application value",
                  numeric: true,
                  render: (item) =>
                    item.application_amount_minor === undefined ? (
                      "Missing"
                    ) : (
                      <Money minor={item.application_amount_minor} signed />
                    ),
                },
                {
                  key: "difference",
                  title: "Difference",
                  numeric: true,
                  render: (item) => <Money minor={item.difference_minor} signed />,
                },
                {
                  key: "reason",
                  title: "Reason",
                  render: (item) => displayLabel(item.reason),
                },
                {
                  key: "exception",
                  title: "Investigation",
                  render: (item) =>
                    item.exception_id ? (
                      <Link
                        className="text-link"
                        href={`/m/${merchant?.merchant_id}/reconciliation/exceptions/${encodeURIComponent(item.exception_id)}`}
                      >
                        Open exception
                      </Link>
                    ) : (
                      "—"
                    ),
                },
                {
                  key: "journal",
                  title: "Ledger",
                  render: (item) =>
                    item.journal_id ? (
                      <Link
                        className="text-link"
                        href={`/m/${merchant?.merchant_id}/ledger?journal=${encodeURIComponent(item.journal_id)}`}
                      >
                        Open journal
                      </Link>
                    ) : (
                      "—"
                    ),
                },
              ]}
            />
          </section>
        </>
      ) : null}
    </>
  );
}

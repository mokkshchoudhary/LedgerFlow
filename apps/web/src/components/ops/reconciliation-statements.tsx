"use client";

import Link from "next/link";
import { useMemo } from "react";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ErrorMessage, UtcTime } from "@/components/dashboard";
import { DataTable, displayLabel, Money, StatusBadge } from "@/components/ui";
import { useAddressQuery, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Page, ReconciliationComparison, Statement } from "@/lib/api-types";

export function StatementVersions() {
  const { merchant } = useSessionContext();
  const { revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const cursor = params.get("statement_cursor") ?? "";
  const trail = useMemo(() => {
    try {
      const value: unknown = JSON.parse(params.get("statement_trail") ?? "[]");
      return Array.isArray(value) && value.every((item) => typeof item === "string") ? value : [];
    } catch {
      return [];
    }
  }, [params]);
  const path = merchant
    ? `${merchantPath(merchant.merchant_id, "statements")}${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`
    : null;
  const data = useLiveApiData<Page<Statement>>(path, revision);
  const statements = data.data?.items ?? [];
  const left = params.get("left") ?? "";
  const right = params.get("right") ?? "";
  const comparePath =
    merchant && left && right && left !== right
      ? `${merchantPath(merchant.merchant_id, "statements/compare")}?${new URLSearchParams({ left, right })}`
      : null;
  const comparison = useLiveApiData<ReconciliationComparison>(comparePath, revision);

  function nextPage(next: string) {
    update({ statement_cursor: next, statement_trail: JSON.stringify([...trail, cursor]) });
  }
  function previousPage() {
    const previous = trail.at(-1) ?? "";
    update({
      statement_cursor: previous || null,
      statement_trail: JSON.stringify(trail.slice(0, -1)),
    });
  }

  return (
    <section className="ops-panel" aria-labelledby="statement-versions-heading">
      <h2 id="statement-versions-heading">Statement versions</h2>
      <ErrorMessage error={data.error} title="Statement list unavailable" />
      <DataTable
        caption="Imported statement versions"
        rows={statements}
        loading={data.loading}
        error={data.error?.message}
        empty="No statements have been imported for this merchant."
        columns={[
          {
            key: "identifier",
            title: "Statement",
            render: (item) => (
              <Link
                className="text-link"
                href={`/m/${merchant?.merchant_id}/reconciliation/statements/${encodeURIComponent(item.id)}`}
              >
                {item.statement_identifier}
              </Link>
            ),
          },
          { key: "revision", title: "Revision", render: (item) => item.revision },
          {
            key: "status",
            title: "Status",
            render: (item) => <StatusBadge status={item.status} />,
          },
          {
            key: "coverage",
            title: "Coverage",
            render: (item) => (
              <>
                <UtcTime value={item.period_start} /> to <UtcTime value={item.period_end} />
              </>
            ),
          },
          {
            key: "closing",
            title: "Closing balance",
            numeric: true,
            render: (item) => <Money minor={item.closing_balance_minor} />,
          },
          { key: "lines", title: "Lines", numeric: true, render: (item) => item.line_count },
          {
            key: "imported",
            title: "Imported",
            render: (item) => <UtcTime value={item.created_at} />,
          },
        ]}
      />
      <div className="pagination">
        <button
          className="button button-secondary"
          type="button"
          disabled={!trail.length}
          onClick={previousPage}
        >
          Previous page
        </button>
        <span>
          {data.data?.next_cursor
            ? "More statement versions available"
            : "End of statement versions"}
        </span>
        <button
          className="button"
          type="button"
          disabled={!data.data?.next_cursor || data.loading}
          onClick={() => data.data?.next_cursor && nextPage(data.data.next_cursor)}
        >
          Next page
        </button>
      </div>
      <section className="dashboard-section" aria-labelledby="revision-comparison-heading">
        <h3 id="revision-comparison-heading">Compare revisions</h3>
        <p>Choose two immutable versions to see which external operation lines changed.</p>
        <div className="filter-row">
          <label className="field" htmlFor="compare-left">
            <span>Earlier version</span>
            <select
              id="compare-left"
              value={left}
              onChange={(event) => update({ left: event.target.value || null })}
            >
              <option value="">Choose a version</option>
              {statements.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.statement_identifier} · revision {item.revision}
                </option>
              ))}
            </select>
          </label>
          <label className="field" htmlFor="compare-right">
            <span>Later version</span>
            <select
              id="compare-right"
              value={right}
              onChange={(event) => update({ right: event.target.value || null })}
            >
              <option value="">Choose a version</option>
              {statements.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.statement_identifier} · revision {item.revision}
                </option>
              ))}
            </select>
          </label>
        </div>
        <ErrorMessage error={comparison.error} title="Revision comparison unavailable" />
        {comparison.data ? (
          <DataTable
            caption={`Revision ${comparison.data.left.revision} compared with ${comparison.data.right.revision}`}
            rows={comparison.data.rows}
            columns={[
              {
                key: "reference",
                title: "Operation reference",
                render: (item) => <code className="wrap-id">{item.operation_reference}</code>,
              },
              { key: "kind", title: "Kind", render: (item) => displayLabel(item.kind) },
              {
                key: "left",
                title: "Earlier amount",
                numeric: true,
                render: (item) =>
                  item.left_amount_minor === undefined ? (
                    "—"
                  ) : (
                    <Money minor={item.left_amount_minor} signed />
                  ),
              },
              {
                key: "right",
                title: "Later amount",
                numeric: true,
                render: (item) =>
                  item.right_amount_minor === undefined ? (
                    "—"
                  ) : (
                    <Money minor={item.right_amount_minor} signed />
                  ),
              },
              { key: "change", title: "Change", render: (item) => item.change },
            ]}
          />
        ) : left && right ? (
          <p role="status">Loading revision comparison…</p>
        ) : null}
      </section>
    </section>
  );
}

"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ErrorMessage, UtcTime } from "@/components/dashboard";
import { DataTable, displayLabel, Money, StatusBadge, TextField } from "@/components/ui";
import { useAddressQuery, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Page, ReconciliationException } from "@/lib/api-types";

const reasons = [
  "amount_mismatch",
  "missing_at_provider",
  "missing_locally",
  "duplicate",
  "timing_pending",
  "conflicting_identity",
] as const;

export function ReconciliationExceptions() {
  const { merchant } = useSessionContext();
  const { revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const status = params.get("exception_status") ?? "open";
  const reason = params.get("reason") ?? "";
  const assignedTo = params.get("assigned_to") ?? "";
  const cursor = params.get("exception_cursor") ?? "";
  const trail = useMemo(() => {
    try {
      const value: unknown = JSON.parse(params.get("exception_trail") ?? "[]");
      return Array.isArray(value) && value.every((item) => typeof item === "string") ? value : [];
    } catch {
      return [];
    }
  }, [params]);
  const [ownerDraft, setOwnerDraft] = useState(assignedTo);
  const path = useMemo(() => {
    if (!merchant) return null;
    const query = new URLSearchParams();
    if (status) query.set("status", status);
    if (reason) query.set("reason", reason);
    if (assignedTo) query.set("assigned_to", assignedTo);
    if (cursor) query.set("cursor", cursor);
    return `${merchantPath(merchant.merchant_id, "exceptions")}?${query}`;
  }, [assignedTo, cursor, merchant, reason, status]);
  const data = useLiveApiData<Page<ReconciliationException>>(path, revision);

  return (
    <section className="ops-panel" aria-labelledby="exceptions-heading">
      <h2 id="exceptions-heading">Exceptions</h2>
      <p>
        Net closing difference can be zero while unmatched movements remain. Open material
        exceptions keep payouts blocked.
      </p>
      <div className="filter-row" aria-label="Exception filters">
        <label className="field" htmlFor="exception-status">
          <span>Status</span>
          <select
            id="exception-status"
            value={status}
            onChange={(event) =>
              update({
                exception_status: event.target.value,
                exception_cursor: null,
                exception_trail: null,
              })
            }
          >
            <option value="">All statuses</option>
            <option value="open">Open</option>
            <option value="investigating">Investigating</option>
            <option value="resolved">Resolved</option>
          </select>
        </label>
        <label className="field" htmlFor="exception-reason">
          <span>Reason</span>
          <select
            id="exception-reason"
            value={reason}
            onChange={(event) =>
              update({ reason: event.target.value, exception_cursor: null, exception_trail: null })
            }
          >
            <option value="">All reasons</option>
            {reasons.map((item) => (
              <option key={item} value={item}>
                {displayLabel(item)}
              </option>
            ))}
          </select>
        </label>
        <TextField
          label="Assigned user ID"
          value={ownerDraft}
          onChange={(event) => setOwnerDraft(event.target.value)}
        />
        <button
          className="button button-secondary"
          type="button"
          onClick={() =>
            update({
              assigned_to: ownerDraft.trim() || null,
              exception_cursor: null,
              exception_trail: null,
            })
          }
        >
          Apply owner filter
        </button>
        <button
          className="text-button"
          type="button"
          onClick={() => {
            setOwnerDraft("");
            update({
              exception_status: null,
              reason: null,
              assigned_to: null,
              exception_cursor: null,
              exception_trail: null,
            });
          }}
        >
          Clear filters
        </button>
      </div>
      <ErrorMessage error={data.error} title="Exceptions unavailable" />
      <DataTable
        caption="Reconciliation exceptions"
        rows={data.data?.items ?? []}
        loading={data.loading}
        error={data.error?.message}
        empty="No exceptions match these filters."
        columns={[
          {
            key: "reference",
            title: "Operation",
            render: (item) => (
              <Link
                className="text-link"
                href={`/m/${merchant?.merchant_id}/reconciliation/exceptions/${encodeURIComponent(item.id)}`}
              >
                <code className="wrap-id">{item.operation_reference}</code>
              </Link>
            ),
          },
          { key: "reason", title: "Reason", render: (item) => displayLabel(item.reason) },
          {
            key: "status",
            title: "Status",
            render: (item) => <StatusBadge status={item.status} />,
          },
          {
            key: "provider",
            title: "Provider",
            numeric: true,
            render: (item) =>
              item.provider_amount_minor === undefined ? (
                "—"
              ) : (
                <Money minor={item.provider_amount_minor} signed />
              ),
          },
          {
            key: "application",
            title: "Application",
            numeric: true,
            render: (item) =>
              item.application_amount_minor === undefined ? (
                "—"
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
            key: "owner",
            title: "Assigned to",
            render: (item) => item.assigned_to?.name ?? "Unassigned",
          },
          {
            key: "created",
            title: "Opened",
            render: (item) => <UtcTime value={item.created_at} />,
          },
        ]}
      />
      <div className="pagination">
        <button
          className="button button-secondary"
          type="button"
          disabled={!trail.length}
          onClick={() => {
            const previous = trail.at(-1) ?? "";
            update({
              exception_cursor: previous || null,
              exception_trail: JSON.stringify(trail.slice(0, -1)),
            });
          }}
        >
          Previous page
        </button>
        <span>{data.data?.next_cursor ? "More exceptions available" : "End of exceptions"}</span>
        <button
          className="button"
          type="button"
          disabled={!data.data?.next_cursor || data.loading}
          onClick={() =>
            update({
              exception_cursor: data.data?.next_cursor ?? null,
              exception_trail: JSON.stringify([...trail, cursor]),
            })
          }
        >
          Next page
        </button>
      </div>
    </section>
  );
}

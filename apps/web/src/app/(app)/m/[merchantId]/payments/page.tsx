"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { PageHeading, ErrorMessage, UtcTime } from "@/components/dashboard";
import {
  Button,
  ConfirmSummary,
  DataTable,
  Dialog,
  DisabledReason,
  Money,
  MoneyField,
  Select,
  StatusBadge,
  TextField,
} from "@/components/ui";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useAddressQuery, useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Page, PaymentSummary } from "@/lib/api-types";
import { parseMoney } from "@/lib/money";

type AcceptedPayment = {
  payment_id: string;
  operation_id: string;
  status: string;
  status_url: string;
};
function readTrail(raw: string | null): string[] {
  if (!raw) return [];
  try {
    const decoded: unknown = JSON.parse(raw);
    return Array.isArray(decoded) && decoded.every((item) => typeof item === "string")
      ? decoded
      : [];
  } catch {
    return [];
  }
}

function DebouncedSearch({
  initialValue,
  onCommit,
}: {
  initialValue: string;
  onCommit: (value: string) => void;
}) {
  const [draft, setDraft] = useState(() => ({ external: initialValue, value: initialValue }));
  if (draft.external !== initialValue) setDraft({ external: initialValue, value: initialValue });
  const value = draft.value;
  useEffect(() => {
    const timer = setTimeout(() => {
      if (value !== initialValue) onCommit(value);
    }, 300);
    return () => clearTimeout(timer);
  }, [initialValue, onCommit, value]);
  return (
    <TextField
      label="Search order, operation or provider reference"
      value={value}
      onChange={(event) => setDraft((current) => ({ ...current, value: event.target.value }))}
    />
  );
}

export default function PaymentsPage() {
  const { merchant, csrfToken, hasPermission, session } = useSessionContext();
  const { status: liveStatus, revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const q = params.get("q") ?? "";
  const status = params.get("status") ?? "";
  const from = params.get("from") ?? "";
  const to = params.get("to") ?? "";
  const cursor = params.get("cursor") ?? "";
  const trail = readTrail(params.get("trail"));
  const [orderReference, setOrderReference] = useState("");
  const [amount, setAmount] = useState("");
  const [paymentMethod, setPaymentMethod] = useState<"sim_success" | "sim_decline">("sim_success");
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [pending, setPending] = useState(false);
  const pendingRef = useRef(false);
  const [responseStatus, setResponseStatus] = useState("");
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const [created, setCreated] = useState<AcceptedPayment | null>(null);
  const intent = useIntentKey();
  const canCreate = session.session_kind === "standard" && hasPermission("payments.create");

  const commitSearch = useCallback(
    (value: string) => update({ q: value || null, cursor: null, trail: null }, "replace"),
    [update],
  );
  const path = useMemo(() => {
    if (!merchant) return null;
    const query = new URLSearchParams();
    if (q) query.set("q", q);
    if (status) query.set("status", status);
    if (from) query.set("from", from);
    if (to) query.set("to", to);
    if (cursor) query.set("cursor", cursor);
    return `${merchantPath(merchant.merchant_id, "payments")}${query.size ? `?${query}` : ""}`;
  }, [cursor, from, merchant, q, status, to]);
  const data = useLiveApiData<Page<PaymentSummary>>(path, revision);

  function changeFilter(key: string, value: string) {
    update({ [key]: value || null, cursor: null, trail: null }, "push");
  }
  function nextPage(nextCursor: string) {
    update({ cursor: nextCursor, trail: JSON.stringify([...trail, cursor]) }, "push");
  }
  function previousPage() {
    if (!trail.length) return;
    const nextTrail = trail.slice(0, -1);
    update(
      {
        cursor: trail[trail.length - 1] || null,
        trail: nextTrail.length ? JSON.stringify(nextTrail) : null,
      },
      "push",
    );
  }

  function showConfirmation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    try {
      if (!orderReference.trim()) return;
      parseMoney(amount);
      setActionError(null);
      setConfirmOpen(true);
    } catch (error) {
      setActionError(
        new ApiError(
          422,
          "invalid_amount",
          error instanceof Error ? error.message : "Enter a positive amount",
          "",
        ),
      );
    }
  }

  async function submitPayment() {
    if (!merchant || !hasPermission("payments.create") || pendingRef.current) return;
    pendingRef.current = true;
    setPending(true);
    setActionError(null);
    setResponseStatus("");
    try {
      const result = await apiRequestWithMeta<AcceptedPayment>(
        merchantPath(merchant.merchant_id, "payments"),
        {
          method: "POST",
          body: {
            order_reference: orderReference.trim(),
            amount_minor: parseMoney(amount),
            currency: "GBP",
            payment_method: paymentMethod,
          },
          csrfToken,
          intent: intent.getIntent(),
        },
      );
      setCreated(result.data);
      setResponseStatus(`HTTP ${result.status}`);
      setConfirmOpen(false);
      data.refetch();
    } catch (error) {
      setActionError(
        error instanceof ApiError
          ? error
          : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
      );
      setConfirmOpen(false);
    } finally {
      pendingRef.current = false;
      setPending(false);
    }
  }

  return (
    <>
      <PageHeading
        title="Payments"
        subtitle="Search and filter captured payment commands, then submit an idempotent simulator request."
      />
      <p className="data-as-of">
        Updates: <strong>{liveStatus}</strong>
      </p>
      <section className="dashboard-section">
        <h2>Find payments</h2>
        <div className="filter-grid">
          <DebouncedSearch initialValue={q} onCommit={commitSearch} />
          <Select
            label="Status"
            value={status}
            onChange={(event) => changeFilter("status", event.target.value)}
          >
            <option value="">All statuses</option>
            <option value="accepted">Accepted</option>
            <option value="processing">Processing</option>
            <option value="unknown">Unknown</option>
            <option value="succeeded">Succeeded</option>
            <option value="failed">Failed</option>
          </Select>
          <TextField
            label="From (UTC)"
            type="datetime-local"
            value={from ? from.slice(0, 16) : ""}
            onChange={(event) =>
              changeFilter("from", event.target.value ? `${event.target.value}:00Z` : "")
            }
          />
          <TextField
            label="To (UTC, exclusive)"
            type="datetime-local"
            value={to ? to.slice(0, 16) : ""}
            onChange={(event) =>
              changeFilter("to", event.target.value ? `${event.target.value}:00Z` : "")
            }
          />
        </div>
        <ErrorMessage error={data.error} />
        <DataTable
          caption="Payments"
          loading={data.loading}
          error={data.error?.message}
          rows={data.data?.items ?? []}
          columns={[
            {
              key: "order",
              title: "Order",
              render: (row) => (
                <Link
                  className="text-link"
                  href={`/m/${merchant?.merchant_id}/payments/${encodeURIComponent(row.id)}`}
                >
                  {row.order_reference}
                </Link>
              ),
            },
            {
              key: "status",
              title: "Status",
              render: (row) => <StatusBadge status={row.status} />,
            },
            {
              key: "amount",
              title: "Gross",
              numeric: true,
              render: (row) => <Money minor={row.amount_minor} />,
            },
            {
              key: "fee",
              title: "Fee",
              numeric: true,
              render: (row) => <Money minor={row.fee_minor} />,
            },
            {
              key: "refundable",
              title: "Refundable",
              numeric: true,
              render: (row) => <Money minor={row.refundable_minor} />,
            },
            {
              key: "created",
              title: "Created",
              render: (row) => <UtcTime value={row.created_at} />,
            },
            {
              key: "operation",
              title: "Operation",
              render: (row) => <code className="wrap-id">{row.operation_id}</code>,
            },
          ]}
        />
        <div className="pagination">
          <Button
            type="button"
            className="button-secondary"
            disabled={!trail.length}
            onClick={previousPage}
          >
            Previous page
          </Button>
          <span>{data.data?.next_cursor ? "More records available" : "End of records"}</span>
          <Button
            type="button"
            disabled={!data.data?.next_cursor || data.loading}
            onClick={() => data.data?.next_cursor && nextPage(data.data.next_cursor)}
          >
            Next page
          </Button>
        </div>
      </section>
      {session.session_kind === "showcase" ? (
        <p className="readonly-label">Read-only showcase · payment submission is unavailable</p>
      ) : (
        <section className="dashboard-section">
          <h2>Submit payment</h2>
          <p>
            Only simulator outcomes are accepted. The order reference is unique within this
            merchant.
          </p>
          {!canCreate ? (
            <DisabledReason reason="Your session does not have permission to create payments." />
          ) : null}
          <form className="action-form" onSubmit={showConfirmation}>
            <TextField
              label="Order reference"
              value={orderReference}
              onChange={(event) => {
                setOrderReference(event.target.value);
                intent.edited();
                setCreated(null);
              }}
              required
              maxLength={80}
            />
            <MoneyField
              label="Amount (GBP)"
              hint="Use pounds and pence, for example 125.00."
              value={amount}
              onChange={(event) => {
                setAmount(event.target.value);
                intent.edited();
                setCreated(null);
              }}
              required
            />
            <Select
              label="Simulator outcome"
              value={paymentMethod}
              onChange={(event) => {
                setPaymentMethod(event.target.value as "sim_success" | "sim_decline");
                intent.edited();
                setCreated(null);
              }}
            >
              <option value="sim_success">sim_success</option>
              <option value="sim_decline">sim_decline</option>
            </Select>
            <Button type="submit" disabled={!canCreate || pending}>
              Review payment
            </Button>
          </form>
          {actionError ? (
            <div className="action-feedback error-text" role="alert">
              HTTP {actionError.status}: {actionError.message}
              {actionError.correlationId ? (
                <span>
                  {" "}
                  Reference: <code>{actionError.correlationId}</code>
                </span>
              ) : null}
            </div>
          ) : null}
          {responseStatus ? (
            <p className="action-feedback" role="status">
              Response status: {responseStatus}.{" "}
              {created ? (
                <Link
                  className="text-link"
                  href={`/m/${merchant?.merchant_id}/payments/${encodeURIComponent(created.payment_id)}`}
                >
                  Open payment
                </Link>
              ) : null}
            </p>
          ) : null}
          {!canCreate ? (
            <DisabledReason reason="Payment creation requires the payments.create permission." />
          ) : null}
        </section>
      )}
      <Dialog
        open={session.session_kind === "standard" && confirmOpen}
        title="Confirm payment request"
        onClose={() => setConfirmOpen(false)}
      >
        <ConfirmSummary
          title="Payment command"
          items={[
            { label: "Order reference", value: orderReference.trim() },
            { label: "Amount", value: <Money minor={parseMoneySafe(amount)} /> },
            { label: "Currency", value: "GBP" },
            { label: "Simulator outcome", value: paymentMethod },
            {
              label: "Idempotency",
              value: "A stable key will be reused if this unchanged request is retried.",
            },
          ]}
        />
        <div className="dialog-actions">
          <Button type="button" disabled={pending} onClick={submitPayment}>
            {pending ? "Submitting…" : "Confirm and submit"}
          </Button>
          <Button type="button" className="button-secondary" onClick={() => setConfirmOpen(false)}>
            Cancel
          </Button>
        </div>
      </Dialog>
    </>
  );
}

function parseMoneySafe(value: string): number {
  try {
    return parseMoney(value);
  } catch {
    return 0;
  }
}

"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useMemo, useRef, useState, type FormEvent } from "react";
import { PageHeading, ErrorMessage, UtcTime } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import {
  Button,
  ConfirmSummary,
  DataTable,
  Dialog,
  DisabledReason,
  Money,
  MoneyField,
  StatusBadge,
  Timeline,
} from "@/components/ui";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { PaymentDetail, TimelineEntry } from "@/lib/api-types";
import { parseMoney } from "@/lib/money";

type AcceptedRefund = { refund_id: string; status: string };
function safeParse(value: string): number | null {
  try {
    return parseMoney(value);
  } catch {
    return null;
  }
}

export default function PaymentDetailsPage() {
  const params = useParams<{ merchantId: string; id: string }>();
  const paymentId = params.id;
  const { merchant, csrfToken, hasPermission, session } = useSessionContext();
  const { status: liveStatus, revision } = useLiveStatus();
  const path = merchant
    ? merchantPath(merchant.merchant_id, `payments/${encodeURIComponent(paymentId)}`)
    : null;
  const data = useLiveApiData<PaymentDetail>(path, revision);
  const [refundAmount, setRefundAmount] = useState("");
  const [dialogOpen, setDialogOpen] = useState(false);
  const [pending, setPending] = useState(false);
  const pendingRef = useRef(false);
  const [responseStatus, setResponseStatus] = useState("");
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const [accepted, setAccepted] = useState<AcceptedRefund | null>(null);
  const intent = useIntentKey();
  const payment = data.data;
  const requested = safeParse(refundAmount);
  const canSubmit = Boolean(
    payment &&
    session.session_kind === "standard" &&
    hasPermission("refunds.request") &&
    requested !== null &&
    requested > 0 &&
    requested <= payment.refundable.max_request_minor &&
    !payment.refundable.blocked_reason,
  );
  const timeline = useMemo(
    () =>
      (payment?.timeline ?? [])
        .concat(...(payment?.refunds.map((refund) => refund.timeline) ?? []))
        .sort((left, right) => left.at.localeCompare(right.at)),
    [payment],
  );

  function reviewRefund(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setActionError(null);
    if (canSubmit) setDialogOpen(true);
  }
  async function submitRefund() {
    if (!merchant || !payment || !canSubmit || pendingRef.current || requested === null) return;
    pendingRef.current = true;
    setPending(true);
    setActionError(null);
    setResponseStatus("");
    try {
      const result = await apiRequestWithMeta<AcceptedRefund>(
        merchantPath(merchant.merchant_id, `payments/${encodeURIComponent(payment.id)}/refunds`),
        {
          method: "POST",
          body: { amount_minor: requested },
          csrfToken,
          intent: intent.getIntent(),
        },
      );
      setAccepted(result.data);
      setResponseStatus(`HTTP ${result.status}`);
      setDialogOpen(false);
      data.refetch();
    } catch (error) {
      setActionError(
        error instanceof ApiError
          ? error
          : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
      );
      setDialogOpen(false);
    } finally {
      pendingRef.current = false;
      setPending(false);
    }
  }

  return (
    <>
      <PageHeading
        title={payment ? `Payment ${payment.order_reference}` : "Payment details"}
        subtitle="One payment command, its provider evidence and its resulting financial effect."
      />
      <p className="data-as-of">
        Updates: <strong>{liveStatus}</strong>
      </p>
      <ErrorMessage error={data.error} title="Payment could not be loaded" />
      {data.loading && !payment ? <p role="status">Loading payment…</p> : null}
      {payment ? (
        <>
          <section className="dashboard-section">
            <div className="section-heading">
              <div>
                <h2>Payment state</h2>
                <p>
                  Payment history remains available when refunds change the remaining refundable
                  amount.
                </p>
              </div>
              <StatusBadge status={payment.status} />
            </div>
            <dl className="detail-grid">
              <div>
                <dt>Order reference</dt>
                <dd>{payment.order_reference}</dd>
              </div>
              <div>
                <dt>{payment.status === "succeeded" ? "Gross captured" : "Requested amount"}</dt>
                <dd>
                  <Money minor={payment.amount_minor} />
                </dd>
              </div>
              <div>
                <dt>{payment.status === "succeeded" ? "Platform fee" : "Fee if captured"}</dt>
                <dd>
                  <Money minor={payment.fee_minor} />
                </dd>
              </div>
              <div>
                <dt>Refunded</dt>
                <dd>
                  <Money minor={payment.refunded_minor} />
                </dd>
              </div>
              <div>
                <dt>Remaining refundable</dt>
                <dd>
                  <Money minor={payment.refundable.refundable_minor} />
                </dd>
              </div>
              <div>
                <dt>Fee rule snapshot</dt>
                <dd>{payment.fee_rule}</dd>
              </div>
              <div>
                <dt>Operation</dt>
                <dd>
                  <code className="wrap-id">{payment.operation_id}</code>
                </dd>
              </div>
              <div>
                <dt>Provider reference</dt>
                <dd>
                  <code className="wrap-id">{payment.provider_reference}</code>
                </dd>
              </div>
              <div>
                <dt>Created</dt>
                <dd>
                  <UtcTime value={payment.created_at} />
                </dd>
              </div>
            </dl>
            {payment.journal_id ? (
              <p>
                <Link
                  className="text-link"
                  href={`/m/${merchant?.merchant_id}/ledger?journal=${encodeURIComponent(payment.journal_id)}`}
                >
                  Open capture journal
                </Link>
              </p>
            ) : null}
          </section>

          <section className="effect-panel">
            <h2>
              {payment.status === "succeeded"
                ? "Why this resulted in one financial effect"
                : "What is known so far"}
            </h2>
            <p>{payment.effect.explanation}</p>
            <p>
              The merchant made {payment.effect.http_attempts} HTTP attempt
              {payment.effect.http_attempts === 1 ? "" : "s"}. The processor confirmed{" "}
              {payment.effect.provider_operations} operation
              {payment.effect.provider_operations === 1 ? "" : "s"}. The application received{" "}
              {payment.effect.callbacks_received} callback
              {payment.effect.callbacks_received === 1 ? "" : "s"} and ignored{" "}
              {payment.effect.duplicates_ignored} duplicate
              {payment.effect.duplicates_ignored === 1 ? "" : "s"}. Exactly{" "}
              {payment.effect.journals} journal{payment.effect.journals === 1 ? "" : "s"} resulted.
            </p>
            {payment.status === "unknown" ? (
              <p className="unknown-explanation">
                <strong>Do not submit another charge.</strong>{" "}
                {payment.retry_risk_reason ??
                  "The processor outcome is not yet known. The existing operation must be resolved before another charge is considered."}
              </p>
            ) : null}
          </section>

          <section className="dashboard-section">
            <h2>Refund capacity</h2>
            <p>
              Refunds preserve the original platform fee. A refund must fit both remaining payment
              capacity and merchant funds available after reservations.
            </p>
            <dl className="detail-grid">
              <div>
                <dt>Captured gross</dt>
                <dd>
                  <Money minor={payment.refundable.captured_minor} />
                </dd>
              </div>
              <div>
                <dt>Successful refunds</dt>
                <dd>
                  <Money minor={payment.refundable.refunded_minor} />
                </dd>
              </div>
              <div>
                <dt>Pending refund holds</dt>
                <dd>
                  <Money minor={payment.refundable.pending_minor} />
                </dd>
              </div>
              <div>
                <dt>Still refundable</dt>
                <dd>
                  <Money minor={payment.refundable.refundable_minor} />
                </dd>
              </div>
              <div>
                <dt>Merchant available</dt>
                <dd>
                  <Money minor={payment.refundable.merchant_available_minor} />
                </dd>
              </div>
              <div>
                <dt>Maximum request now</dt>
                <dd>
                  <Money minor={payment.refundable.max_request_minor} />
                </dd>
              </div>
            </dl>
            {session.session_kind === "showcase" ? (
              <p className="readonly-label">Read-only showcase · refunds cannot be requested</p>
            ) : (
              <form className="action-form" onSubmit={reviewRefund}>
                <MoneyField
                  label="Partial refund amount (GBP)"
                  hint="Pounds and pence, up to the current maximum shown above."
                  value={refundAmount}
                  onChange={(event) => {
                    setRefundAmount(event.target.value);
                    intent.edited();
                    setAccepted(null);
                  }}
                  required
                />
                <div className="refund-preview">
                  <strong>Preview after this refund</strong>
                  <span>
                    Remaining refundable:{" "}
                    <Money
                      minor={
                        requested !== null
                          ? Math.max(0, payment.refundable.refundable_minor - requested)
                          : payment.refundable.refundable_minor
                      }
                    />
                  </span>
                  <span>
                    Merchant available after reservation is consumed:{" "}
                    <Money
                      minor={
                        requested !== null
                          ? Math.max(0, payment.refundable.merchant_available_minor - requested)
                          : payment.refundable.merchant_available_minor
                      }
                    />
                  </span>
                  <span>
                    Platform fee returned: <Money minor={0} />
                  </span>
                </div>
                {payment.refundable.blocked_reason ? (
                  <DisabledReason reason={payment.refundable.blocked_reason} />
                ) : requested !== null && requested > payment.refundable.max_request_minor ? (
                  <DisabledReason reason="The amount exceeds the payment capacity or merchant funds currently available." />
                ) : !hasPermission("refunds.request") ? (
                  <DisabledReason reason="Your session does not have permission to request refunds." />
                ) : null}
                <Button type="submit" disabled={!canSubmit || pending}>
                  Review refund
                </Button>
              </form>
            )}
            {actionError ? (
              <p className="action-feedback error-text" role="alert">
                HTTP {actionError.status}: {actionError.message}
                {actionError.correlationId ? ` Reference: ${actionError.correlationId}` : ""}
              </p>
            ) : null}
            {responseStatus ? (
              <p className="action-feedback" role="status">
                Response status: {responseStatus}
                {accepted ? ` — refund ${accepted.refund_id} is ${accepted.status}.` : "."}
              </p>
            ) : null}
          </section>

          <section className="dashboard-section">
            <h2>Refund history</h2>
            <DataTable
              caption="Refunds for this payment"
              rows={payment.refunds}
              columns={[
                {
                  key: "id",
                  title: "Refund",
                  render: (refund) => <code className="wrap-id">{refund.refund_id}</code>,
                },
                {
                  key: "status",
                  title: "Status",
                  render: (refund) => <StatusBadge status={refund.status} />,
                },
                {
                  key: "amount",
                  title: "Amount",
                  numeric: true,
                  render: (refund) => <Money minor={refund.amount_minor} />,
                },
                {
                  key: "created",
                  title: "Requested",
                  render: (refund) => <UtcTime value={refund.created_at} />,
                },
                {
                  key: "actor",
                  title: "Requested by",
                  render: (refund) => refund.requested_by.name,
                },
                {
                  key: "journal",
                  title: "Journal",
                  render: (refund) =>
                    refund.journal_id ? (
                      <Link
                        className="text-link"
                        href={`/m/${merchant?.merchant_id}/ledger?journal=${encodeURIComponent(refund.journal_id)}`}
                      >
                        {refund.journal_id}
                      </Link>
                    ) : (
                      "—"
                    ),
                },
              ]}
            />
          </section>
          <section className="dashboard-section">
            <h2>Payment timeline</h2>
            <Timeline
              events={timeline.map((item: TimelineEntry) => ({
                title: item.title,
                time: item.at,
                detail: item.detail,
                outcome: item.outcome,
              }))}
            />
          </section>
        </>
      ) : null}
      <Dialog
        open={session.session_kind === "standard" && dialogOpen}
        title="Confirm partial refund"
        onClose={() => setDialogOpen(false)}
      >
        {payment && requested !== null ? (
          <ConfirmSummary
            title="Refund command"
            items={[
              { label: "Order reference", value: payment.order_reference },
              { label: "Refund", value: <Money minor={requested} /> },
              {
                label: "Refundable remaining",
                value: <Money minor={payment.refundable.refundable_minor - requested} />,
              },
              {
                label: "Merchant available after hold",
                value: <Money minor={payment.refundable.merchant_available_minor - requested} />,
              },
              { label: "Fee handling", value: "Original platform fee stays earned." },
            ]}
          />
        ) : null}
        <div className="dialog-actions">
          <Button type="button" disabled={pending} onClick={submitRefund}>
            {pending ? "Submitting…" : "Confirm refund"}
          </Button>
          <Button type="button" className="button-secondary" onClick={() => setDialogOpen(false)}>
            Cancel
          </Button>
        </div>
      </Dialog>
    </>
  );
}

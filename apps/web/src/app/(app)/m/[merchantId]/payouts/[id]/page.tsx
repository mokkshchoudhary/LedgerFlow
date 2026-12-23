"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useRef, useState } from "react";
import { PageHeading, ErrorMessage, UtcTime } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import {
  Button,
  ConfirmSummary,
  Dialog,
  DisabledReason,
  Money,
  StatusBadge,
  TextField,
  Timeline,
} from "@/components/ui";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Payout } from "@/lib/api-types";

export default function PayoutDetailsPage() {
  const { merchant, csrfToken, hasPermission, session } = useSessionContext();
  const { status: liveStatus, revision } = useLiveStatus();
  const params = useParams<{ merchantId: string; id: string }>();
  const path = merchant
    ? merchantPath(merchant.merchant_id, `payouts/${encodeURIComponent(params.id)}`)
    : null;
  const data = useLiveApiData<Payout>(path, revision);
  const [action, setAction] = useState<"approve" | "reject" | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [pending, setPending] = useState(false);
  const pendingRef = useRef(false);
  const [responseStatus, setResponseStatus] = useState("");
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const intent = useIntentKey();
  const payout = data.data;
  const isRequester = payout?.requested_by.id === session.user.id;
  const allowed = Boolean(
    payout &&
    session.session_kind === "standard" &&
    hasPermission("payouts.decide") &&
    payout.can_decide &&
    !isRequester,
  );
  const blockedReason = isRequester
    ? "Two-person approval: the requester cannot approve or reject their own payout. Sign in as a different authorised reviewer."
    : (payout?.decide_blocked_reason ??
      (!hasPermission("payouts.decide")
        ? "Your session does not have permission to decide payouts."
        : undefined));

  async function decide() {
    if (
      !merchant ||
      !payout ||
      !action ||
      !allowed ||
      pendingRef.current ||
      (action === "reject" && !rejectReason.trim())
    )
      return;
    pendingRef.current = true;
    setPending(true);
    setActionError(null);
    setResponseStatus("");
    try {
      const result = await apiRequestWithMeta<Payout>(
        merchantPath(
          merchant.merchant_id,
          `payouts/${encodeURIComponent(payout.payout_id)}/${action}`,
        ),
        {
          method: "POST",
          body: action === "reject" ? { reason: rejectReason.trim() } : undefined,
          csrfToken,
          intent: intent.getIntent(),
        },
      );
      setResponseStatus(`HTTP ${result.status}`);
      setAction(null);
      data.refetch();
    } catch (error) {
      setActionError(
        error instanceof ApiError
          ? error
          : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
      );
      setAction(null);
    } finally {
      pendingRef.current = false;
      setPending(false);
    }
  }

  return (
    <>
      <PageHeading
        title="Payout decision"
        subtitle="Review the request, its reservation and the provider evidence before deciding."
      />
      <p className="data-as-of">
        Updates: <strong>{liveStatus}</strong>
      </p>
      <ErrorMessage error={data.error} title="Payout could not be loaded" />
      {data.loading && !payout ? <p role="status">Loading payout…</p> : null}
      {payout ? (
        <>
          <section className="dashboard-section">
            <div className="section-heading">
              <h2>Request details</h2>
              <StatusBadge status={payout.status} />
            </div>
            <dl className="detail-grid">
              <div>
                <dt>Amount</dt>
                <dd>
                  <Money minor={payout.amount_minor} />
                </dd>
              </div>
              <div>
                <dt>Requested by</dt>
                <dd>{payout.requested_by.name}</dd>
              </div>
              <div>
                <dt>Requested at</dt>
                <dd>
                  <UtcTime value={payout.created_at} />
                </dd>
              </div>
              <div>
                <dt>Reservation</dt>
                <dd>
                  {payout.reservation ? `${payout.reservation.status} · ` : "None · "}
                  <Money minor={payout.reservation?.amount_minor ?? 0} />
                </dd>
              </div>
              <div>
                <dt>Provider reference</dt>
                <dd>
                  <code className="wrap-id">{payout.provider_reference ?? "Not dispatched"}</code>
                </dd>
              </div>
              <div>
                <dt>Decision</dt>
                <dd>
                  {payout.decided_by
                    ? `${payout.decided_by.name} · ${payout.decision_reason ?? payout.status}`
                    : "Awaiting a reviewer"}
                </dd>
              </div>
              <div>
                <dt>Expires</dt>
                <dd>
                  {payout.expires_at ? <UtcTime value={payout.expires_at} /> : "Not specified"}
                </dd>
              </div>
            </dl>
            {payout.journal_id ? (
              <p>
                <Link
                  className="text-link"
                  href={`/m/${merchant?.merchant_id}/ledger?journal=${encodeURIComponent(payout.journal_id)}`}
                >
                  Open payout journal
                </Link>
              </p>
            ) : null}
          </section>
          <section className="dashboard-section">
            <h2>Decision</h2>
            {isRequester ? (
              <p className="hold-notice">
                <strong>Two-person rule.</strong> You requested this payout. A different authorised
                user must sign out and sign in before this request can be approved or rejected.
              </p>
            ) : null}
            {!allowed ? (
              <DisabledReason
                reason={blockedReason ?? "This payout is not available for a decision."}
              />
            ) : null}
            {session.session_kind === "showcase" ? (
              <p className="readonly-label">
                Read-only showcase · payout decisions are unavailable
              </p>
            ) : (
              <div className="decision-actions">
                <Button
                  type="button"
                  disabled={!allowed || pending}
                  onClick={() => {
                    intent.edited();
                    setAction("approve");
                    setActionError(null);
                  }}
                >
                  Review approval
                </Button>
                <Button
                  type="button"
                  className="button-secondary"
                  disabled={!allowed || pending}
                  onClick={() => {
                    intent.edited();
                    setAction("reject");
                    setActionError(null);
                  }}
                >
                  Review rejection
                </Button>
              </div>
            )}
            {actionError ? (
              <p role="alert" className="action-feedback error-text">
                HTTP {actionError.status}: {actionError.message}
                {actionError.correlationId ? ` Reference: ${actionError.correlationId}` : ""}
              </p>
            ) : null}
            {responseStatus ? (
              <p role="status" className="action-feedback">
                Response status: {responseStatus}. The payout record is being refreshed.
              </p>
            ) : null}
          </section>
          <section className="dashboard-section">
            <h2>Payout timeline</h2>
            <Timeline
              events={payout.timeline.map((item) => ({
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
        open={session.session_kind === "standard" && action !== null}
        title={action === "approve" ? "Confirm payout approval" : "Confirm payout rejection"}
        onClose={() => setAction(null)}
      >
        {action === "reject" ? (
          <div className="action-form">
            <TextField
              label="Reason for rejection"
              value={rejectReason}
              onChange={(event) => {
                setRejectReason(event.target.value);
                intent.edited();
              }}
              maxLength={500}
              required
            />
          </div>
        ) : null}
        {payout ? (
          <ConfirmSummary
            title="Payout decision summary"
            items={[
              { label: "Payout", value: payout.payout_id },
              { label: "Amount", value: <Money minor={payout.amount_minor} /> },
              { label: "Requested by", value: payout.requested_by.name },
              { label: "Your identity", value: session.user.username },
              {
                label: "Decision",
                value:
                  action === "approve"
                    ? "Approve and dispatch the simulated provider payout"
                    : "Reject and release this reservation",
              },
              ...(action === "reject"
                ? [{ label: "Reason", value: rejectReason || "Enter a reason" }]
                : []),
            ]}
          />
        ) : null}
        <div className="dialog-actions">
          <Button
            type="button"
            disabled={!allowed || pending || (action === "reject" && !rejectReason.trim())}
            onClick={decide}
          >
            {pending
              ? "Saving decision…"
              : action === "approve"
                ? "Confirm approval"
                : "Confirm rejection"}
          </Button>
          <Button type="button" className="button-secondary" onClick={() => setAction(null)}>
            Cancel
          </Button>
        </div>
      </Dialog>
    </>
  );
}

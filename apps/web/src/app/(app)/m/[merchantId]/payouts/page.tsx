"use client";

import Link from "next/link";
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
  Select,
  StatusBadge,
} from "@/components/ui";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useAddressQuery, useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Balances, Page, Payout } from "@/lib/api-types";
import { parseMoney } from "@/lib/money";

function parseAmount(value: string): number | null {
  try {
    return parseMoney(value);
  } catch {
    return null;
  }
}
function trailFrom(value: string | null): string[] {
  if (!value) return [];
  try {
    const result: unknown = JSON.parse(value);
    return Array.isArray(result) && result.every((part) => typeof part === "string") ? result : [];
  } catch {
    return [];
  }
}
type PayoutAccepted = Pick<
  Payout,
  | "payout_id"
  | "amount_minor"
  | "status"
  | "created_at"
  | "requested_by"
  | "currency"
  | "can_decide"
  | "timeline"
>;

export default function PayoutsPage() {
  const { merchant, csrfToken, hasPermission, session } = useSessionContext();
  const { status: liveStatus, revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const status = params.get("status") ?? "";
  const cursor = params.get("cursor") ?? "";
  const trail = trailFrom(params.get("trail"));
  const [amount, setAmount] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [pending, setPending] = useState(false);
  const pendingRef = useRef(false);
  const [responseStatus, setResponseStatus] = useState("");
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const [created, setCreated] = useState<PayoutAccepted | null>(null);
  const intent = useIntentKey();
  const balancesPath = merchant ? merchantPath(merchant.merchant_id, "balances") : null;
  const listPath = useMemo(() => {
    if (!merchant) return null;
    const query = new URLSearchParams();
    if (status) query.set("status", status);
    if (cursor) query.set("cursor", cursor);
    return `${merchantPath(merchant.merchant_id, "payouts")}${query.size ? `?${query}` : ""}`;
  }, [cursor, merchant, status]);
  const balancesData = useLiveApiData<Balances>(balancesPath, revision);
  const payoutsData = useLiveApiData<Page<Payout>>(listPath, revision);
  const requested = parseAmount(amount);
  const balances = balancesData.data;
  const canRequest = Boolean(
    session.session_kind === "standard" &&
    hasPermission("payouts.request") &&
    balances &&
    !balances.payout_hold.held &&
    requested !== null &&
    requested > 0 &&
    requested <= balances.available_minor,
  );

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
  function reviewRequest(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setActionError(null);
    if (canRequest) setConfirmOpen(true);
  }

  async function submitPayout() {
    if (!merchant || !canRequest || requested === null || pendingRef.current) return;
    pendingRef.current = true;
    setPending(true);
    setActionError(null);
    setResponseStatus("");
    try {
      const result = await apiRequestWithMeta<PayoutAccepted>(
        merchantPath(merchant.merchant_id, "payouts"),
        {
          method: "POST",
          body: { amount_minor: requested },
          csrfToken,
          intent: intent.getIntent(),
        },
      );
      setCreated(result.data);
      setResponseStatus(`HTTP ${result.status}`);
      setConfirmOpen(false);
      balancesData.refetch();
      payoutsData.refetch();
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
        title="Payouts"
        subtitle="Request a hold on available merchant funds, then have a different reviewer decide."
      />
      <p className="data-as-of">
        Updates: <strong>{liveStatus}</strong>
      </p>
      <section className="dashboard-section">
        <h2>Current payout position</h2>
        <ErrorMessage error={balancesData.error} />
        <div className="metric-grid metric-grid-small">
          {balances ? (
            <>
              <div className="metric-plain">
                <span className="metric-label">Payable</span>
                <strong>
                  <Money minor={balances.payable_minor} />
                </strong>
              </div>
              <div className="metric-plain">
                <span className="metric-label">Reserved</span>
                <strong>
                  <Money minor={balances.reserved_minor} />
                </strong>
              </div>
              <div className="metric-plain">
                <span className="metric-label">Available</span>
                <strong>
                  <Money minor={balances.available_minor} />
                </strong>
              </div>
              <div className="metric-plain">
                <span className="metric-label">Processor clearing</span>
                <strong>
                  <Money minor={balances.clearing_minor} />
                </strong>
              </div>
            </>
          ) : (
            <p role="status">Loading balances…</p>
          )}
        </div>
        {balances?.payout_hold.held ? (
          <p className="hold-notice">
            <strong>New payouts are blocked.</strong>{" "}
            {balances.payout_hold.reason ??
              "An unresolved material reconciliation exception must be resolved first."}{" "}
            {balances.payout_hold.open_exceptions}{" "}
            {balances.payout_hold.open_exceptions === 1 ? "open exception." : "open exceptions."}{" "}
            <Link
              className="text-link"
              href={`/m/${merchant?.merchant_id}/reconciliation?view=exceptions`}
            >
              Review reconciliation exceptions
            </Link>
          </p>
        ) : null}
        <p className="data-as-of">As of {balances ? <UtcTime value={balances.as_of} /> : "—"}</p>
      </section>

      {session.session_kind === "showcase" ? (
        <p className="readonly-label">Read-only showcase · payout requests cannot be created</p>
      ) : (
        <section className="dashboard-section">
          <h2>Request payout</h2>
          <p>
            A request reserves the amount immediately and creates no journal until the provider
            succeeds.
          </p>
          {!hasPermission("payouts.request") ? (
            <DisabledReason reason="Your session does not have permission to request payouts." />
          ) : null}
          {balances?.payout_hold.held ? (
            <DisabledReason
              reason={
                balances.payout_hold.reason ?? "An open material exception blocks payout requests."
              }
            />
          ) : null}
          <form className="action-form" onSubmit={reviewRequest}>
            <MoneyField
              label="Payout amount (GBP)"
              value={amount}
              onChange={(event) => {
                setAmount(event.target.value);
                intent.edited();
                setCreated(null);
              }}
              hint={
                balances
                  ? "The current maximum is shown in the available balance above."
                  : "Load current balances to preview the reservation."
              }
              required
            />
            <div className="refund-preview">
              <strong>Hold preview</strong>
              <span>
                Current available:{" "}
                {balances ? <Money minor={balances.available_minor} /> : "Loading…"}
              </span>
              <span>
                New reservation:{" "}
                {requested !== null ? <Money minor={requested} /> : "Enter an amount"}
              </span>
              <span>
                Available after hold:{" "}
                {balances && requested !== null ? (
                  <Money minor={Math.max(0, balances.available_minor - requested)} />
                ) : (
                  "—"
                )}
              </span>
            </div>
            {balances && requested !== null && requested > balances.available_minor ? (
              <DisabledReason reason="The amount is greater than currently available funds." />
            ) : null}
            <Button type="submit" disabled={!canRequest || pending}>
              Review payout request
            </Button>
          </form>
          {actionError ? (
            <p className="action-feedback error-text" role="alert">
              HTTP {actionError.status}: {actionError.message}
              {actionError.correlationId ? ` Reference: ${actionError.correlationId}` : ""}
            </p>
          ) : null}
          {responseStatus ? (
            <p className="action-feedback" role="status">
              Response status: {responseStatus}
              {created ? (
                <>
                  {" "}
                  — request{" "}
                  <Link
                    className="text-link"
                    href={`/m/${merchant?.merchant_id}/payouts/${encodeURIComponent(created.payout_id)}`}
                  >
                    {created.payout_id}
                  </Link>{" "}
                  is awaiting approval.
                </>
              ) : (
                "."
              )}
            </p>
          ) : null}
        </section>
      )}

      <section className="dashboard-section">
        <h2>Payout requests</h2>
        <div className="filter-inline">
          <Select
            label="Payout status"
            value={status}
            onChange={(event) =>
              update({ status: event.target.value || null, cursor: null, trail: null }, "push")
            }
          >
            <option value="">All statuses</option>
            <option value="awaiting_approval">Awaiting approval</option>
            <option value="accepted">Accepted</option>
            <option value="processing">Processing</option>
            <option value="unknown">Unknown</option>
            <option value="succeeded">Succeeded</option>
            <option value="failed">Failed</option>
            <option value="rejected">Rejected</option>
            <option value="expired">Expired</option>
          </Select>
        </div>
        <ErrorMessage error={payoutsData.error} />
        <DataTable
          caption="Payout request history"
          loading={payoutsData.loading}
          error={payoutsData.error?.message}
          rows={payoutsData.data?.items ?? []}
          columns={[
            {
              key: "id",
              title: "Payout",
              render: (payout) => (
                <Link
                  className="text-link"
                  href={`/m/${merchant?.merchant_id}/payouts/${encodeURIComponent(payout.payout_id)}`}
                >
                  {payout.payout_id}
                </Link>
              ),
            },
            {
              key: "status",
              title: "Status",
              render: (payout) => <StatusBadge status={payout.status} />,
            },
            {
              key: "amount",
              title: "Amount",
              numeric: true,
              render: (payout) => <Money minor={payout.amount_minor} />,
            },
            {
              key: "requester",
              title: "Requested by",
              render: (payout) => payout.requested_by.name,
            },
            {
              key: "created",
              title: "Created",
              render: (payout) => <UtcTime value={payout.created_at} />,
            },
            {
              key: "hold",
              title: "Reservation",
              render: (payout) =>
                payout.reservation ? (
                  <>
                    {payout.reservation.status}: <Money minor={payout.reservation.amount_minor} />
                  </>
                ) : (
                  "No reservation"
                ),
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
          <span>
            {payoutsData.data?.next_cursor ? "More requests available" : "End of requests"}
          </span>
          <Button
            type="button"
            disabled={!payoutsData.data?.next_cursor || payoutsData.loading}
            onClick={() => payoutsData.data?.next_cursor && nextPage(payoutsData.data.next_cursor)}
          >
            Next page
          </Button>
        </div>
      </section>
      <Dialog
        open={session.session_kind === "standard" && confirmOpen}
        title="Confirm payout request"
        onClose={() => setConfirmOpen(false)}
      >
        <ConfirmSummary
          title="Reservation request"
          items={[
            { label: "Amount", value: requested !== null ? <Money minor={requested} /> : "—" },
            {
              label: "Current available",
              value: balances ? <Money minor={balances.available_minor} /> : "—",
            },
            {
              label: "Available after hold",
              value:
                balances && requested !== null ? (
                  <Money minor={balances.available_minor - requested} />
                ) : (
                  "—"
                ),
            },
            {
              label: "Decision rule",
              value: "A different authorised user must approve or reject this request.",
            },
          ]}
        />
        <div className="dialog-actions">
          <Button type="button" disabled={pending} onClick={submitPayout}>
            {pending ? "Submitting…" : "Confirm request"}
          </Button>
          <Button type="button" className="button-secondary" onClick={() => setConfirmOpen(false)}>
            Cancel
          </Button>
        </div>
      </Dialog>
    </>
  );
}

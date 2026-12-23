"use client";

import Link from "next/link";
import { useEffect, useMemo, useState, type FormEvent } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  PageHeading,
  RecordMetric,
  CountMetric,
  DashboardHref,
  ErrorMessage,
  UtcTime,
  pluralize,
  daysWithMovement,
} from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { useAddressQuery, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Overview } from "@/lib/api-types";
import { formatMoney } from "@/lib/money";
import { TextField } from "@/components/ui";

const dateInput = (date: Date) => date.toISOString().slice(0, 10);

export default function OverviewPage() {
  const { merchant } = useSessionContext();
  const { status: liveStatus, revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const [defaults, setDefaults] = useState<{ from: string; to: string } | null>(null);
  useEffect(() => {
    const timer = setTimeout(() => {
      const now = new Date();
      const todayUtc = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate());
      setDefaults({
        from: dateInput(new Date(todayUtc - 29 * 86400000)),
        to: dateInput(new Date(todayUtc + 86400000)),
      });
    }, 0);
    return () => clearTimeout(timer);
  }, []);
  useEffect(() => {
    if (defaults && (!params.has("from") || !params.has("to")))
      update(
        {
          from: params.get("from") ?? `${defaults.from}T00:00:00Z`,
          to: params.get("to") ?? `${defaults.to}T00:00:00Z`,
        },
        "replace",
      );
  }, [defaults, params, update]);
  const from = params.get("from") || (defaults ? `${defaults.from}T00:00:00Z` : "");
  const to = params.get("to") || (defaults ? `${defaults.to}T00:00:00Z` : "");
  const path = useMemo(
    () =>
      merchant && from && to
        ? `${merchantPath(merchant.merchant_id, "overview")}?${new URLSearchParams({ from, to })}`
        : null,
    [from, merchant, to],
  );
  const data = useLiveApiData<Overview>(path, revision);

  function applyPeriod(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const fromDraft = String(form.get("from") ?? "");
    const toDraft = String(form.get("to") ?? "");
    if (!fromDraft || !toDraft || fromDraft >= toDraft) return;
    update({ from: `${fromDraft}T00:00:00Z`, to: `${toDraft}T00:00:00Z` }, "push");
  }

  const overview = data.data;
  const range = overview
    ? `from=${encodeURIComponent(overview.period.from)}&to=${encodeURIComponent(overview.period.to)}`
    : "";
  const paymentRecords = merchant
    ? `/m/${encodeURIComponent(merchant.merchant_id)}/payments?${range}`
    : undefined;
  const payoutRecords = merchant
    ? `/m/${encodeURIComponent(merchant.merchant_id)}/payouts?${range}`
    : undefined;
  const ledgerRecords = merchant
    ? `/m/${encodeURIComponent(merchant.merchant_id)}/ledger`
    : undefined;
  const chartData = overview
    ? daysWithMovement(overview.daily).map((day) => ({
        ...day,
        refunded_minor: -day.refunded_minor,
        paid_out_minor: -day.paid_out_minor,
      }))
    : [];
  const emptyMovementDays = (overview?.daily.length ?? 0) - chartData.length;

  return (
    <>
      <PageHeading
        title="Overview"
        subtitle="Operations that need attention, current balances and period movement."
      />
      <form
        className="period-form"
        onSubmit={applyPeriod}
        aria-label="Overview interval"
        key={`${params.toString()}-${defaults?.from ?? ""}`}
      >
        <TextField
          label="From (UTC)"
          name="from"
          type="date"
          defaultValue={params.get("from")?.slice(0, 10) ?? defaults?.from ?? ""}
          required
        />
        <TextField
          label="To (UTC, exclusive)"
          name="to"
          type="date"
          defaultValue={params.get("to")?.slice(0, 10) ?? defaults?.to ?? ""}
          required
        />
        <button className="button button-secondary" type="submit">
          Apply interval
        </button>
      </form>
      <p className="data-as-of">
        Connection: <strong>{liveStatus}</strong>
        {overview ? (
          <>
            {" "}
            · Balances as of <UtcTime value={overview.as_of} />
          </>
        ) : null}
      </p>
      <ErrorMessage error={data.error} />
      {!overview && data.loading ? <p role="status">Loading overview…</p> : null}
      {overview ? (
        <>
          <section className="dashboard-section">
            <h2>Next actions</h2>
            {overview.next_actions.length ? (
              <ol className="action-list">
                {overview.next_actions.map((action) => {
                  const href = merchant
                    ? DashboardHref({ merchantId: merchant.merchant_id, href: action.href })
                    : undefined;
                  return (
                    <li key={action.code} className={`action-item severity-${action.severity}`}>
                      <div>
                        <strong>{action.title}</strong>
                        <p>{action.detail}</p>
                      </div>
                      <span className="action-count">{pluralize(action.count, "item")}</span>
                      {href ? (
                        <Link className="text-link" href={href}>
                          Review records
                        </Link>
                      ) : (
                        <span className="disabled-reason">
                          This action belongs to a later dashboard area.
                        </span>
                      )}
                    </li>
                  );
                })}
              </ol>
            ) : (
              <p>No outstanding operator actions.</p>
            )}
          </section>

          <section className="dashboard-section">
            <div className="section-heading">
              <div>
                <h2>Point-in-time balances</h2>
                <p>
                  Available and reserved amounts are a current position, not activity during the
                  selected interval.
                </p>
              </div>
              <span>
                As of <UtcTime value={overview.as_of} />
              </span>
            </div>
            <div className="metric-grid">
              <RecordMetric
                label="Merchant payable"
                minor={overview.balances.payable_minor}
                href={ledgerRecords}
              />
              <RecordMetric
                label="Reserved"
                minor={overview.balances.reserved_minor}
                href={payoutRecords}
              />
              <RecordMetric
                label="Available"
                minor={overview.balances.available_minor}
                href={payoutRecords}
              />
              <RecordMetric
                label="Processor clearing"
                minor={overview.balances.clearing_minor}
                href={ledgerRecords}
              />
              <RecordMetric
                label="Platform fee revenue"
                minor={overview.balances.revenue_minor}
                href={ledgerRecords}
              />
            </div>
            <div className="metric-grid metric-grid-small">
              <CountMetric
                label="Pending operations"
                count={overview.pending.operations}
                href={
                  merchant ? `/m/${merchant.merchant_id}/payments?status=processing` : undefined
                }
              />
              <CountMetric
                label="Unknown outcomes"
                count={overview.pending.unknown}
                href={merchant ? `/m/${merchant.merchant_id}/payments?status=unknown` : undefined}
                detail="Do not charge again until resolved"
              />
              <CountMetric
                label="Payouts awaiting approval"
                count={overview.pending.awaiting_approval}
                href={
                  merchant
                    ? `/m/${merchant.merchant_id}/payouts?status=awaiting_approval`
                    : undefined
                }
              />
              <CountMetric
                label="Open discrepancies"
                count={overview.open_exceptions.count}
                detail={`${formatMoney(overview.open_exceptions.absolute_minor)} absolute`}
                href={
                  merchant ? `/m/${merchant.merchant_id}/reconciliation?view=exceptions` : undefined
                }
              />
            </div>
          </section>

          <section className="dashboard-section">
            <div className="section-heading">
              <div>
                <h2>Period flows</h2>
                <p>
                  Activity in the selected half-open UTC interval ({overview.period.from} to{" "}
                  {overview.period.to}).
                </p>
              </div>
            </div>
            <div className="metric-grid">
              <RecordMetric
                label="Gross captured"
                minor={overview.flows.gross_captured_minor}
                href={paymentRecords}
                count={overview.flows.capture_count}
              />
              <RecordMetric
                label="Refunded"
                minor={-overview.flows.refunded_minor}
                href={paymentRecords}
                signed
                count={overview.flows.refund_count}
              />
              <RecordMetric
                label="Fees earned"
                minor={overview.flows.fees_minor}
                href={ledgerRecords}
              />
              <RecordMetric
                label="Paid out"
                minor={-overview.flows.paid_out_minor}
                href={payoutRecords}
                signed
                count={overview.flows.payout_count}
              />
            </div>
            <div className="chart-section">
              <h3>Daily clearing movement</h3>
              <p>
                Captures increase clearing. Refunds and payouts reduce it. Patterns and signed table
                rows distinguish each movement without colour.
              </p>
              <div className="chart-frame">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={chartData} margin={{ top: 12, right: 8, bottom: 4, left: 8 }}>
                    <defs>
                      <pattern
                        id="capture-pattern"
                        width="7"
                        height="7"
                        patternUnits="userSpaceOnUse"
                      >
                        <path d="M0 7L7 0" stroke="var(--accent)" strokeWidth="2" />
                      </pattern>
                      <pattern
                        id="refund-pattern"
                        width="7"
                        height="7"
                        patternUnits="userSpaceOnUse"
                      >
                        <path d="M0 1H7" stroke="var(--warning)" strokeWidth="2" />
                      </pattern>
                      <pattern
                        id="payout-pattern"
                        width="7"
                        height="7"
                        patternUnits="userSpaceOnUse"
                      >
                        <path d="M1 0V7" stroke="var(--danger)" strokeWidth="2" />
                      </pattern>
                    </defs>
                    <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" />
                    <XAxis dataKey="date" tick={{ fill: "var(--muted)", fontSize: 11 }} />
                    <YAxis
                      tickFormatter={(value: number) => formatMoney(value)}
                      tick={{ fill: "var(--muted)", fontSize: 11 }}
                    />
                    <Tooltip
                      formatter={(value) => formatMoney(Number(value), { signed: true })}
                      labelFormatter={(label) => `UTC day ${label}`}
                      contentStyle={{
                        background: "var(--surface)",
                        borderColor: "var(--border)",
                        color: "var(--text)",
                      }}
                    />
                    <Legend />
                    <Bar
                      name="Capture (+)"
                      dataKey="captured_minor"
                      fill="url(#capture-pattern)"
                      isAnimationActive={false}
                    />
                    <Bar
                      name="Refund (−)"
                      dataKey="refunded_minor"
                      fill="url(#refund-pattern)"
                      isAnimationActive={false}
                    />
                    <Bar
                      name="Payout (−)"
                      dataKey="paid_out_minor"
                      fill="url(#payout-pattern)"
                      isAnimationActive={false}
                    />
                  </BarChart>
                </ResponsiveContainer>
              </div>
              <div className="table-wrap">
                <table className="chart-data">
                  <caption>Daily movement values, in GBP</caption>
                  <thead>
                    <tr>
                      <th scope="col">UTC date</th>
                      <th scope="col" className="numeric">
                        Capture (+)
                      </th>
                      <th scope="col" className="numeric">
                        Refund (−)
                      </th>
                      <th scope="col" className="numeric">
                        Payout (−)
                      </th>
                      <th scope="col">Records</th>
                    </tr>
                  </thead>
                  <tbody>
                    {chartData.map((day) => {
                      const dayStart = new Date(`${day.date}T00:00:00Z`);
                      const nextDay = new Date(dayStart.getTime() + 86400000)
                        .toISOString()
                        .slice(0, 10);
                      const dailyRange = `from=${day.date}T00%3A00%3A00Z&to=${nextDay}T00%3A00%3A00Z`;
                      return (
                        <tr key={day.date}>
                          <th scope="row">{day.date}</th>
                          <td className="numeric">
                            <Link
                              className="text-link"
                              href={
                                merchant ? `/m/${merchant.merchant_id}/payments?${dailyRange}` : "#"
                              }
                            >
                              <span className="sr-only">Open capture records: </span>
                              {formatMoney(day.captured_minor, { signed: true })}
                            </Link>
                          </td>
                          <td className="numeric">
                            <Link
                              href={
                                merchant ? `/m/${merchant.merchant_id}/payments?${dailyRange}` : "#"
                              }
                            >
                              <span className="sr-only">Open refund records: </span>
                              {formatMoney(day.refunded_minor, { signed: true })}
                            </Link>
                          </td>
                          <td className="numeric">
                            <Link
                              href={
                                merchant ? `/m/${merchant.merchant_id}/payouts?${dailyRange}` : "#"
                              }
                            >
                              <span className="sr-only">Open payout records: </span>
                              {formatMoney(day.paid_out_minor, { signed: true })}
                            </Link>
                          </td>
                          <td>
                            <Link
                              href={
                                merchant ? `/m/${merchant.merchant_id}/payments?${dailyRange}` : "#"
                              }
                            >
                              Payments and payouts
                            </Link>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
              <p className="data-as-of">
                {emptyMovementDays} {emptyMovementDays === 1 ? "day had" : "days had"} no movement.
              </p>
            </div>
          </section>
        </>
      ) : null}
    </>
  );
}

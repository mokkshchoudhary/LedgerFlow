import Link from "next/link";
import { DashboardHref, UtcTime } from "@/components/dashboard";
import { DataTable, displayLabel, Money, StatusBadge } from "@/components/ui";
import type { Activity } from "@/lib/api-types";

export function ActivityHealthPanel({
  activity,
  merchantId,
}: {
  activity: Activity;
  merchantId: string;
}) {
  return (
    <>
      <section className="dashboard-section">
        <h2>Relay and operation health</h2>
        <div className="metric-grid metric-grid-small">
          <div className="metric-plain">
            <span className="metric-label">Pending outbox</span>
            <strong>{activity.outbox.pending}</strong>
            <span className="metric-count">
              Oldest {activity.outbox.oldest_seconds ?? 0} seconds
            </span>
          </div>
          <div className="metric-plain">
            <span className="metric-label">Processing operations</span>
            <strong>{activity.operations.processing}</strong>
          </div>
          <div className="metric-plain">
            <span className="metric-label">Unknown outcomes</span>
            <strong>{activity.operations.unknown}</strong>
          </div>
          <div className="metric-plain">
            <span className="metric-label">Needs attention</span>
            <strong>{activity.operations.needs_attention}</strong>
          </div>
        </div>
        <DataTable
          caption="Message queues"
          rows={activity.queues}
          columns={[
            {
              key: "name",
              title: "Queue",
              render: (queue) => <code>{queue.name}</code>,
            },
            { key: "purpose", title: "Purpose", render: (queue) => queue.purpose },
            {
              key: "messages",
              title: "Messages",
              numeric: true,
              render: (queue) => queue.messages ?? "Not reported",
            },
            {
              key: "available",
              title: "Broker",
              render: (queue) => (
                <span className={`activity-value ${queue.available ? "" : "unavailable"}`}>
                  {queue.available ? "Available" : "Unavailable"}
                </span>
              ),
            },
          ]}
        />
      </section>
      <section className="dashboard-section">
        <h2>Unknown and stuck operations</h2>
        <DataTable
          caption="Operations needing inspection"
          rows={activity.items}
          empty="No operation needs attention."
          columns={[
            {
              key: "operation",
              title: "Operation",
              render: (item) => {
                const href = DashboardHref({ merchantId, href: item.href });
                return href ? (
                  <Link className="text-link" href={href}>
                    <code className="activity-id">{item.operation_id}</code>
                  </Link>
                ) : (
                  <code className="activity-id">{item.operation_id}</code>
                );
              },
            },
            { key: "kind", title: "Kind", render: (item) => displayLabel(item.kind) },
            {
              key: "status",
              title: "Status",
              render: (item) => <StatusBadge status={item.status} />,
            },
            {
              key: "reference",
              title: "Provider reference",
              render: (item) => (
                <code className="wrap-id">{item.provider_reference ?? "Not assigned"}</code>
              ),
            },
            {
              key: "amount",
              title: "Amount",
              numeric: true,
              render: (item) => <Money minor={item.amount_minor} />,
            },
            {
              key: "age",
              title: "Age",
              numeric: true,
              render: (item) => `${item.age_seconds} seconds`,
            },
            { key: "attempts", title: "Attempts", numeric: true, render: (item) => item.attempts },
            {
              key: "next",
              title: "Next check",
              render: (item) =>
                item.next_check_at ? <UtcTime value={item.next_check_at} /> : "Not scheduled",
            },
            {
              key: "reason",
              title: "Reason",
              render: (item) => (item.reason ? displayLabel(item.reason) : "—"),
            },
          ]}
        />
      </section>
      <section className="dashboard-section">
        <h2>Ledger invariants</h2>
        <p
          className={activity.invariants.ok ? "balance-check" : "balance-check unbalanced"}
          role="status"
        >
          {activity.invariants.ok
            ? "All reported invariants passed"
            : "Invariant failures require investigation"}{" "}
          · checked <UtcTime value={activity.invariants.checked_at} />
        </p>
        {activity.invariants.failures.length ? (
          <DataTable
            caption="Invariant failures"
            rows={activity.invariants.failures}
            columns={[
              { key: "code", title: "Code", render: (item) => item.code },
              { key: "detail", title: "Detail", render: (item) => item.detail },
            ]}
          />
        ) : null}
      </section>
    </>
  );
}

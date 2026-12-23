import Link from "next/link";
import { UtcTime } from "@/components/dashboard";
import { displayLabel, Money, StatusBadge } from "@/components/ui";
import type { ReconciliationException } from "@/lib/api-types";

export function ExceptionOverview({
  exception,
  merchantId,
}: {
  exception: ReconciliationException;
  merchantId: string;
}) {
  return (
    <section className="dashboard-section">
      <div className="section-heading">
        <h2>Exception details</h2>
        <StatusBadge status={exception.status} />
      </div>
      <dl className="detail-grid">
        <div>
          <dt>Operation reference</dt>
          <dd>
            <code className="wrap-id">{exception.operation_reference}</code>
          </dd>
        </div>
        <div>
          <dt>Reason</dt>
          <dd>{displayLabel(exception.reason)}</dd>
        </div>
        <div>
          <dt>Material</dt>
          <dd>{exception.material ? "Yes" : "No"}</dd>
        </div>
        <div>
          <dt>Provider value</dt>
          <dd>
            {exception.provider_amount_minor === undefined ? (
              "Missing"
            ) : (
              <Money minor={exception.provider_amount_minor} signed />
            )}
          </dd>
        </div>
        <div>
          <dt>Application value</dt>
          <dd>
            {exception.application_amount_minor === undefined ? (
              "Missing"
            ) : (
              <Money minor={exception.application_amount_minor} signed />
            )}
          </dd>
        </div>
        <div>
          <dt>Signed difference</dt>
          <dd>
            <Money minor={exception.difference_minor} signed />
          </dd>
        </div>
        <div>
          <dt>Assigned to</dt>
          <dd>{exception.assigned_to?.name ?? "Unassigned"}</dd>
        </div>
        <div>
          <dt>Opened</dt>
          <dd>
            <UtcTime value={exception.created_at} />
          </dd>
        </div>
        {exception.evidence_run_id ? (
          <div>
            <dt>Proving run</dt>
            <dd>
              <Link
                className="text-link"
                href={`/m/${merchantId}/reconciliation/runs/${encodeURIComponent(exception.evidence_run_id)}`}
              >
                {exception.evidence_run_id}
              </Link>
            </dd>
          </div>
        ) : null}
      </dl>
      <p>
        <Link
          className="text-link"
          href={`/m/${merchantId}/reconciliation/runs/${encodeURIComponent(exception.run_id)}`}
        >
          Open original run
        </Link>{" "}
        ·{" "}
        <Link
          className="text-link"
          href={`/m/${merchantId}/reconciliation/statements/${encodeURIComponent(exception.statement_id)}`}
        >
          Open source statement
        </Link>
      </p>
    </section>
  );
}

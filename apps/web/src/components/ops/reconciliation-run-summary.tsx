import { UtcTime } from "@/components/dashboard";
import { Money, StatusBadge } from "@/components/ui";
import type { ReconciliationRun } from "@/lib/api-types";

function DifferenceSentence({ minor }: { minor: number }) {
  if (minor === 0) return <>Provider and ledger closing balances match.</>;
  return minor > 0 ? (
    <>
      Provider reports <Money minor={Math.abs(minor)} /> more than the ledger.
    </>
  ) : (
    <>
      Provider reports <Money minor={Math.abs(minor)} /> less than the ledger.
    </>
  );
}

export function ReconciliationRunSummary({
  run,
  merchantId,
}: {
  run: ReconciliationRun;
  merchantId: string;
}) {
  const base = `/api/lf/v1/merchants/${encodeURIComponent(merchantId)}/reconciliation-runs/${encodeURIComponent(run.id)}/export`;
  const closingBalancesDiffer = run.provider_closing_minor !== run.application_closing_minor;
  const isClean =
    run.status === "clean" && !closingBalancesDiffer && run.open_material_exceptions === 0;
  return (
    <section className="dashboard-section">
      <div className="section-heading">
        <div>
          <h2>Run status</h2>
          <p>
            Statement {run.statement_identifier}, revision {run.statement_revision}
          </p>
        </div>
        <StatusBadge
          status={closingBalancesDiffer && run.status === "clean" ? "exceptions" : run.status}
        />
      </div>
      <dl className="detail-grid">
        <div>
          <dt>Created</dt>
          <dd>
            <UtcTime value={run.created_at} />
          </dd>
        </div>
        <div>
          <dt>Cut-off</dt>
          <dd>
            <UtcTime value={run.cutoff_at} />
          </dd>
        </div>
        <div>
          <dt>Grace window</dt>
          <dd>{run.grace_seconds} seconds</dd>
        </div>
        <div>
          <dt>Provider closing balance</dt>
          <dd>
            <Money minor={run.provider_closing_minor} />
          </dd>
        </div>
        <div>
          <dt>Application closing balance</dt>
          <dd>
            <Money minor={run.application_closing_minor} />
          </dd>
        </div>
        <div>
          <dt>Signed difference (provider − ledger)</dt>
          <dd>
            <Money minor={run.difference_minor} signed />
          </dd>
        </div>
      </dl>
      <p className="difference-value">
        <DifferenceSentence minor={run.difference_minor} />
        {run.open_material_exceptions === 0 && run.status !== "clean" ? (
          <> Resolved, 0 open.</>
        ) : null}
      </p>
      {closingBalancesDiffer ? (
        <p className="notice-warning" role="status">
          Closing balances differ, so this run is not clean
          {run.open_material_exceptions > 0
            ? ` and ${run.open_material_exceptions} ${run.open_material_exceptions === 1 ? "material exception remains" : "material exceptions remain"} open`
            : ""}
          . New payouts remain blocked while material exceptions are open.
        </p>
      ) : run.difference_minor === 0 && run.open_material_exceptions > 0 ? (
        <p className="notice-warning" role="status">
          The closing balance difference is zero, but {run.open_material_exceptions} material
          {run.open_material_exceptions === 1 ? " exception remains" : " exceptions remain"} open.
          This run is not clean and new payouts remain blocked.
        </p>
      ) : isClean ? (
        <p className="balance-check" role="status">
          All material exceptions are cleared and this run is clean.
        </p>
      ) : null}
      {run.status === "pending" ? (
        <p className="notice-warning" role="status">
          Only timing differences remain inside the {run.grace_seconds}-second grace window. This
          run is pending and is not clean.
        </p>
      ) : null}
      {run.status === "queued" || run.status === "running" ? (
        <p role="status">This reconciliation run is {run.status}.</p>
      ) : null}
      <p>
        Unmatched provider total: <Money minor={run.unmatched_provider_minor} />, the absolute sum
        of every provider line that is not exact. Unmatched application total:{" "}
        <Money minor={run.unmatched_application_minor} />, the absolute sum of every application
        movement that is not exact.
      </p>
      <div className="export-actions">
        <span>Export this run:</span>
        <a className="button button-secondary" href={`${base}?format=csv`}>
          CSV
        </a>
        <a className="button button-secondary" href={`${base}?format=json`}>
          JSON
        </a>
      </div>
    </section>
  );
}

"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useAddressQuery } from "@/lib/data-hooks";
import { ErrorMessage, PageHeading, UtcTime } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useIntentKey, useLiveApiData } from "@/lib/data-hooks";
import { Button, DataTable, DisabledReason, StatusBadge } from "@/components/ui";
import { DemoStepView } from "@/components/ops/demo-step";
import type { DemoRun, Page } from "@/lib/api-types";

const demoPath = "/v1/demo/runs";

export default function DemoLabPage() {
  const { session, merchant, csrfToken, hasPermission, refreshSession } = useSessionContext();
  const { status: liveStatus, revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const [pollRefresh, setPollRefresh] = useState(0);
  const [pending, setPending] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const intent = useIntentKey();
  const list = useLiveApiData<Page<DemoRun>>(demoPath, revision + pollRefresh);
  const runId = params.get("run") ?? "";
  const runPath = runId ? `${demoPath}/${encodeURIComponent(runId)}` : null;
  const runResult = useLiveApiData<DemoRun>(runPath, revision + pollRefresh);
  const run = runResult.data;
  const mayRun =
    session.session_kind === "standard" &&
    hasPermission("demo.run") &&
    (merchant?.role === "owner" || merchant?.role === "operator");
  const demoEnabled = list.error?.status !== 404;
  const canRun = mayRun && demoEnabled;

  const runInProgress = run?.status === "in_progress";
  useEffect(() => {
    if (!runInProgress) return;
    const timer = setInterval(() => setPollRefresh((value) => value + 1), 5000);
    return () => clearInterval(timer);
  }, [run?.id, runInProgress]);

  const unknownMerchant =
    run && !session.memberships.some((item) => item.merchant_id === run.merchant_id)
      ? run.merchant_id
      : null;
  useEffect(() => {
    if (unknownMerchant) refreshSession();
  }, [refreshSession, unknownMerchant]);

  async function startRun() {
    if (!canRun || pending) return;
    setPending(true);
    setError(null);
    setFeedback("");
    try {
      const result = await apiRequestWithMeta<DemoRun>(demoPath, {
        method: "POST",
        body: { scenario: "lost-response" },
        csrfToken,
        intent: intent.getIntent(),
      });
      update({ run: result.data.id });
      setFeedback(`HTTP ${result.status}: a new isolated demo run was created.`);
      intent.edited();
      list.refetch();
    } catch (caught) {
      setError(
        caught instanceof ApiError
          ? caught
          : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
      );
    } finally {
      setPending(false);
    }
  }

  async function advance() {
    if (!run || pending || !run.next_action?.can_act) return;
    setPending(true);
    setError(null);
    setFeedback("");
    try {
      const result = await apiRequestWithMeta<DemoRun>(
        `${demoPath}/${encodeURIComponent(run.id)}/advance`,
        {
          method: "POST",
          csrfToken,
          intent: intent.getIntent(),
        },
      );
      setFeedback(
        `HTTP ${result.status}: server reported step ${result.data.next_action?.step ?? "complete"}.`,
      );
      intent.edited();
      runResult.refetch();
      list.refetch();
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === "wrong_role") {
        setFeedback(
          "A second person must act as the reviewer. Open a private window, sign in there as the second authorised reviewer, then continue this same run.",
        );
        setError(caught);
      } else {
        setError(
          caught instanceof ApiError
            ? caught
            : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
        );
      }
    } finally {
      setPending(false);
    }
  }

  return (
    <>
      <PageHeading
        title="Demo lab"
        subtitle="Run the six-step lost-response walkthrough against isolated simulator records."
      />
      <p className="data-as-of">
        Progress comes from the demo service. Connection: <strong>{liveStatus}</strong>
      </p>
      {list.error?.status === 404 ? (
        <p className="notice-warning">
          The demo lab is disabled in this local environment. Enable the server demo setting to
          start or inspect runs.
        </p>
      ) : (
        <ErrorMessage error={list.error} title="Demo runs unavailable" />
      )}
      {!mayRun ? (
        <DisabledReason
          reason={
            session.session_kind === "showcase"
              ? "The read-only showcase can inspect existing demo history but cannot start or advance a run."
              : session.session_kind === "standard" && hasPermission("demo.run")
                ? "An owner or operator can start a new demo run."
                : "Your session does not have demo.run permission."
          }
        />
      ) : null}
      {canRun ? (
        <Button type="button" disabled={pending} onClick={startRun}>
          {pending ? "Starting run…" : "Start a new demo run"}
        </Button>
      ) : null}
      {feedback ? (
        <p className="action-feedback" role="status">
          {feedback}
        </p>
      ) : null}
      {error ? (
        <p className="error-state" role="alert">
          HTTP {error.status}: {error.message}
          {error.correlationId ? ` Reference: ${error.correlationId}` : ""}
        </p>
      ) : null}
      {runId ? <ErrorMessage error={runResult.error} title="Selected run unavailable" /> : null}
      {run ? (
        <section className="dashboard-section">
          <div className="section-heading">
            <div>
              <h2>Run {run.id}</h2>
              <p>
                {run.merchant_name} · {run.merchant_id} · created <UtcTime value={run.created_at} />
              </p>
            </div>
            <StatusBadge status={run.status} />
          </div>
          {run.next_action ? (
            <div className="notice-warning">
              <strong>Next action: {run.next_action.label}.</strong> {run.next_action.detail}
              {run.next_action.required_role === "reviewer" && !run.next_action.can_act ? (
                <p>
                  A second person must take this action. Open a private window, sign in as the
                  reviewer there, and open this same run.
                </p>
              ) : null}
            </div>
          ) : (
            <p className="balance-check" role="status">
              The server reports no remaining action for this run.
            </p>
          )}
          {run.next_action && session.session_kind === "standard" ? (
            <div className="action-row">
              <Button
                type="button"
                disabled={pending || !run.next_action.can_act}
                onClick={advance}
              >
                {pending ? "Waiting for server…" : `Continue: ${run.next_action.label}`}
              </Button>
              {!run.next_action.can_act ? (
                <DisabledReason
                  reason={
                    run.next_action.blocked_reason ??
                    `Only the ${run.next_action.required_role} can take this action.`
                  }
                />
              ) : null}
            </div>
          ) : null}
          <p className="data-as-of">
            Run merchant records:{" "}
            <Link className="text-link" href={`/m/${encodeURIComponent(run.merchant_id)}/overview`}>
              Open the isolated run dashboard
            </Link>
          </p>
          <p>
            <a
              className="button button-secondary"
              href={`/api/lf${demoPath}/${encodeURIComponent(run.id)}/evidence`}
            >
              Download sanitised evidence
            </a>
          </p>
          <div className="dashboard-section">
            {run.steps.map((step) => (
              <DemoStepView key={step.number} step={step} merchantId={run.merchant_id} />
            ))}
          </div>
        </section>
      ) : null}
      <section className="dashboard-section">
        <h2>Earlier runs</h2>
        <DataTable
          caption="Demo runs"
          rows={list.data?.items ?? []}
          loading={list.loading}
          error={list.error?.status === 404 ? undefined : list.error?.message}
          empty="No demo runs are available."
          columns={[
            {
              key: "run",
              title: "Run",
              render: (item) => (
                <Button
                  className="text-button"
                  type="button"
                  onClick={() => update({ run: item.id })}
                >
                  {item.id}
                </Button>
              ),
            },
            {
              key: "merchant",
              title: "Isolated merchant",
              render: (item) => `${item.merchant_name} · ${item.merchant_id}`,
            },
            {
              key: "created",
              title: "Created",
              render: (item) => <UtcTime value={item.created_at} />,
            },
            {
              key: "status",
              title: "Status",
              render: (item) => <StatusBadge status={item.status} />,
            },
          ]}
        />
      </section>
    </>
  );
}

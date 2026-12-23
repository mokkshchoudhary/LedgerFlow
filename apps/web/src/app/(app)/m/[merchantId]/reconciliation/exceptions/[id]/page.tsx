"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { ErrorMessage, PageHeading, UtcTime } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ExceptionOverview } from "@/components/ops/exception-overview";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import { Button, DisabledReason, TextField } from "@/components/ui";
import type { Member, Page, ReconciliationException } from "@/lib/api-types";

export default function ExceptionPage() {
  const params = useParams<{ merchantId: string; id: string }>();
  const { merchant, csrfToken, session, hasPermission } = useSessionContext();
  const { revision } = useLiveStatus();
  const [refresh, setRefresh] = useState(0);
  const [ownerId, setOwnerId] = useState("");
  const [note, setNote] = useState("");
  const [resolutionReason, setResolutionReason] = useState("");
  const [pending, setPending] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const intent = useIntentKey();
  const path = merchant
    ? merchantPath(merchant.merchant_id, `exceptions/${encodeURIComponent(params.id)}`)
    : null;
  const exception = useLiveApiData<ReconciliationException>(path, revision + refresh);
  const members = useLiveApiData<Page<Member>>(
    merchant ? merchantPath(merchant.merchant_id, "members") : null,
    revision,
  );
  const current = exception.data;
  const writable = session.session_kind === "standard";
  const canInvestigate = writable && hasPermission("exceptions.investigate");
  const canResolve =
    writable &&
    hasPermission("exceptions.resolve") &&
    Boolean(current?.can_resolve && current.evidence_run_id);

  async function mutate(suffix: "assign" | "notes" | "resolve", body: unknown, label: string) {
    if (!merchant || pending || (suffix === "resolve" ? !canResolve : !canInvestigate)) return;
    setPending(true);
    setError(null);
    setFeedback("");
    try {
      const response = await apiRequestWithMeta<{ status?: string }>(
        merchantPath(merchant.merchant_id, `exceptions/${encodeURIComponent(params.id)}/${suffix}`),
        { method: "POST", body, csrfToken, intent: intent.getIntent() },
      );
      setFeedback(`HTTP ${response.status}: ${label}.`);
      intent.edited();
      setNote("");
      setRefresh((value) => value + 1);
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

  return (
    <>
      <PageHeading
        title="Reconciliation exception"
        subtitle="Keep the original mismatch, investigation history and evidence linked to the proving run."
      />
      <ErrorMessage error={exception.error} title="Exception unavailable" />
      {exception.loading && !current ? <p role="status">Loading exception…</p> : null}
      {current ? (
        <>
          <ExceptionOverview exception={current} merchantId={merchant!.merchant_id} />
          <section className="dashboard-section">
            <h2>Investigation</h2>
            {!canInvestigate ? (
              <DisabledReason
                reason={
                  session.session_kind === "showcase"
                    ? "Read-only showcase sessions cannot investigate exceptions."
                    : "Your session does not have exceptions.investigate permission."
                }
              />
            ) : null}
            {canInvestigate ? (
              <>
                <div className="filter-row">
                  <label className="field" htmlFor="exception-owner">
                    <span>Assign to</span>
                    <select
                      id="exception-owner"
                      value={ownerId}
                      onChange={(event) => {
                        setOwnerId(event.target.value);
                        intent.edited();
                      }}
                    >
                      <option value="">Choose an authorised member</option>
                      {(members.data?.items ?? []).map((member) => (
                        <option key={member.user_id} value={member.user_id}>
                          {member.username} · {member.role}
                        </option>
                      ))}
                    </select>
                  </label>
                  <Button
                    type="button"
                    disabled={!ownerId || pending}
                    onClick={() => mutate("assign", { user_id: ownerId }, "Exception assigned")}
                  >
                    Assign exception
                  </Button>
                </div>
                <div className="action-form">
                  <TextField
                    label="Investigation note"
                    value={note}
                    maxLength={2000}
                    onChange={(event) => {
                      setNote(event.target.value);
                      intent.edited();
                    }}
                  />
                  <Button
                    type="button"
                    className="button-secondary"
                    disabled={!note.trim() || pending}
                    onClick={() =>
                      mutate("notes", { text: note.trim() }, "Investigation note added")
                    }
                  >
                    Add note
                  </Button>
                </div>
              </>
            ) : null}
            <h3>History</h3>
            <ol className="history-list">
              {current.history.map((entry, index) => (
                <li key={`${entry.at}-${entry.action}-${index}`}>
                  <strong>{entry.action}</strong> · {entry.actor.name} ·{" "}
                  <UtcTime value={entry.at} />
                  {entry.note ? <p>{entry.note}</p> : null}
                </li>
              ))}
            </ol>
            <h3>Runs that saw this problem</h3>
            <ul className="history-list">
              {[
                current.run_id,
                ...current.history.flatMap((entry) => (entry.run_id ? [entry.run_id] : [])),
              ]
                .filter((runId, index, all) => all.indexOf(runId) === index)
                .map((runId) => (
                  <li key={runId}>
                    <Link
                      className="text-link"
                      href={`/m/${merchant!.merchant_id}/reconciliation/runs/${encodeURIComponent(runId)}`}
                    >
                      Open run {runId}
                    </Link>
                  </li>
                ))}
            </ul>
          </section>
          <section className="dashboard-section">
            <h2>Resolution evidence</h2>
            {current.status === "resolved" ? (
              <p className="balance-check">
                Resolved by {current.resolved_by?.name ?? "an authorised reviewer"}
                {current.resolved_at ? (
                  <>
                    {" "}
                    at <UtcTime value={current.resolved_at} />
                  </>
                ) : null}
                . {current.resolution?.reason}
              </p>
            ) : null}
            {current.status !== "resolved" ? (
              <>
                {!canResolve ? (
                  <DisabledReason
                    reason={
                      current.resolve_blocked_reason ??
                      (!hasPermission("exceptions.resolve")
                        ? "Your session does not have exceptions.resolve permission."
                        : "A later run must show that this problem is gone before resolution.")
                    }
                  />
                ) : null}
                {canResolve ? (
                  <div className="action-form">
                    <p>
                      Evidence: later run{" "}
                      <Link
                        className="text-link"
                        href={`/m/${merchant!.merchant_id}/reconciliation/runs/${encodeURIComponent(current.evidence_run_id!)}`}
                      >
                        {current.evidence_run_id}
                      </Link>{" "}
                      no longer shows this problem.
                    </p>
                    <TextField
                      label="Resolution reason"
                      value={resolutionReason}
                      maxLength={500}
                      onChange={(event) => {
                        setResolutionReason(event.target.value);
                        intent.edited();
                      }}
                    />
                    <Button
                      type="button"
                      disabled={!resolutionReason.trim() || pending}
                      onClick={() =>
                        mutate(
                          "resolve",
                          {
                            reason: resolutionReason.trim(),
                            evidence_run_id: current.evidence_run_id,
                          },
                          "Exception resolved with the proving run",
                        )
                      }
                    >
                      Resolve with evidence
                    </Button>
                  </div>
                ) : null}
              </>
            ) : null}
            {error ? (
              <p className="error-state" role="alert">
                HTTP {error.status}: {error.message}
                {error.correlationId ? ` Reference: ${error.correlationId}` : ""}
              </p>
            ) : null}
            {feedback ? (
              <p className="action-feedback" role="status">
                {feedback}
              </p>
            ) : null}
          </section>
        </>
      ) : null}
    </>
  );
}

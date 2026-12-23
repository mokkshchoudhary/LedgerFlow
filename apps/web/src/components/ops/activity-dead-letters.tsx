"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { ErrorMessage, UtcTime } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useAddressQuery, useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import {
  Button,
  DataTable,
  Dialog,
  DisabledReason,
  displayLabel,
  TextField,
} from "@/components/ui";
import type { DeadLetter, Page } from "@/lib/api-types";

export function ActivityDeadLetters() {
  const { merchant, csrfToken, session, hasPermission } = useSessionContext();
  const { revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const [selected, setSelected] = useState<DeadLetter | null>(null);
  const [reason, setReason] = useState("");
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const [auditObjectId, setAuditObjectId] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const [refresh, setRefresh] = useState(0);
  const intent = useIntentKey();
  const cursor = params.get("dead_cursor") ?? "";
  const trail = useMemo(() => {
    try {
      const parsed: unknown = JSON.parse(params.get("dead_trail") ?? "[]");
      return Array.isArray(parsed) && parsed.every((item) => typeof item === "string")
        ? parsed
        : [];
    } catch {
      return [];
    }
  }, [params]);
  const deadPath = merchant
    ? `${merchantPath(merchant.merchant_id, "dead-letters")}${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`
    : null;
  const deadLetters = useLiveApiData<Page<DeadLetter>>(deadPath, revision + refresh);
  const writable = session.session_kind === "standard" && hasPermission("deadletters.redrive");

  async function redrive() {
    if (!merchant || !selected || !reason.trim() || !writable || pending) return;
    setPending(true);
    setError(null);
    setMessage("");
    try {
      const result = await apiRequestWithMeta<{ status?: string }>(
        merchantPath(
          merchant.merchant_id,
          `dead-letters/${encodeURIComponent(selected.id)}/redrive`,
        ),
        { method: "POST", body: { reason: reason.trim() }, csrfToken, intent: intent.getIntent() },
      );
      setMessage(`HTTP ${result.status}: redrive requested by ${session.user.username}.`);
      setAuditObjectId(selected.id);
      setSelected(null);
      setReason("");
      intent.edited();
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

  function nextPage(next: string) {
    update({ dead_cursor: next, dead_trail: JSON.stringify([...trail, cursor]) });
  }

  return (
    <>
      <section className="dashboard-section">
        <h2>Dead letters</h2>
        <p>
          Redrive replays the original event and records the operator and reason in audit history.
        </p>
        {!writable ? (
          <DisabledReason
            reason={
              session.session_kind === "showcase"
                ? "Read-only showcase sessions cannot redrive dead letters."
                : "Your session does not have deadletters.redrive permission."
            }
          />
        ) : null}
        <ErrorMessage error={deadLetters.error} title="Dead letters unavailable" />
        <DataTable
          caption="Dead letter records"
          rows={deadLetters.data?.items ?? []}
          loading={deadLetters.loading}
          error={deadLetters.error?.message}
          empty="No dead letters were reported."
          columns={[
            {
              key: "id",
              title: "Dead letter",
              render: (item) => <code className="wrap-id">{item.id}</code>,
            },
            {
              key: "event",
              title: "Event",
              render: (item) => <code className="wrap-id">{item.event_id}</code>,
            },
            { key: "operation", title: "Operation", render: (item) => item.operation_id ?? "—" },
            { key: "reason", title: "Failure", render: (item) => displayLabel(item.reason) },
            { key: "attempts", title: "Attempts", numeric: true, render: (item) => item.attempts },
            {
              key: "created",
              title: "Created",
              render: (item) => <UtcTime value={item.created_at} />,
            },
            {
              key: "redriven",
              title: "Redriven by",
              render: (item) =>
                item.redriven_by ? (
                  <>
                    {item.redriven_by.name}
                    <br />
                    <UtcTime value={item.redriven_at ?? item.created_at} />
                  </>
                ) : (
                  (item.redrive_blocked_reason ?? "Not redriven")
                ),
            },
            {
              key: "action",
              title: "Action",
              render: (item) => (
                <>
                  {writable ? (
                    <Button
                      type="button"
                      className="button-secondary"
                      disabled={Boolean(item.redrive_blocked_reason) || Boolean(item.redriven_at)}
                      onClick={() => {
                        intent.edited();
                        setSelected(item);
                        setReason("");
                        setError(null);
                      }}
                    >
                      {item.redriven_at ? "Redriven" : "Review redrive"}
                    </Button>
                  ) : null}
                  {item.redriven_at ? (
                    <p>
                      <Link
                        className="text-link"
                        href={`/m/${merchant?.merchant_id}/settings?tab=audit&object_id=${encodeURIComponent(item.id)}`}
                      >
                        Audit record
                      </Link>
                    </p>
                  ) : null}
                </>
              ),
            },
          ]}
        />
        <div className="pagination">
          <Button
            className="button-secondary"
            type="button"
            disabled={!trail.length}
            onClick={() => {
              const previous = trail.at(-1) ?? "";
              update({
                dead_cursor: previous || null,
                dead_trail: JSON.stringify(trail.slice(0, -1)),
              });
            }}
          >
            Previous page
          </Button>
          <span>
            {deadLetters.data?.next_cursor ? "More dead letters available" : "End of dead letters"}
          </span>
          <Button
            type="button"
            disabled={!deadLetters.data?.next_cursor || deadLetters.loading}
            onClick={() => deadLetters.data?.next_cursor && nextPage(deadLetters.data.next_cursor)}
          >
            Next page
          </Button>
        </div>
      </section>
      {error ? (
        <p className="error-state" role="alert">
          HTTP {error.status}: {error.message}
          {error.correlationId ? ` Reference: ${error.correlationId}` : ""}
        </p>
      ) : null}
      {message ? (
        <p className="action-feedback" role="status">
          {message}{" "}
          <Link
            className="text-link"
            href={`/m/${merchant?.merchant_id}/settings?tab=audit&object_id=${encodeURIComponent(auditObjectId)}`}
          >
            View audit history
          </Link>
        </p>
      ) : null}
      <Dialog
        open={Boolean(selected)}
        title="Confirm dead letter redrive"
        onClose={() => setSelected(null)}
      >
        {selected ? (
          <>
            <p>
              Replay event <code>{selected.event_id}</code> for operation{" "}
              <code>{selected.operation_id ?? "not linked"}</code>. The event remains idempotent and
              the decision is audited.
            </p>
            <TextField
              label="Reason for redrive"
              value={reason}
              maxLength={500}
              onChange={(event) => {
                setReason(event.target.value);
                intent.edited();
              }}
            />
            <div className="dialog-actions">
              <Button type="button" disabled={!reason.trim() || pending} onClick={redrive}>
                {pending ? "Submitting…" : "Confirm redrive"}
              </Button>
              <Button type="button" className="button-secondary" onClick={() => setSelected(null)}>
                Cancel
              </Button>
            </div>
          </>
        ) : null}
      </Dialog>
    </>
  );
}

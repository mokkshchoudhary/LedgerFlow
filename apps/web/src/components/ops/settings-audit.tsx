"use client";

import { useMemo, useState } from "react";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ErrorMessage, UtcTime } from "@/components/dashboard";
import { DataTable, TextField } from "@/components/ui";
import { useAddressQuery, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { AuditRecord, Page } from "@/lib/api-types";

export function SettingsAudit() {
  const { merchant } = useSessionContext();
  const { revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const actor = params.get("actor") ?? "";
  const action = params.get("action") ?? "";
  const objectId = params.get("object_id") ?? "";
  const from = params.get("audit_from") ?? "";
  const to = params.get("audit_to") ?? "";
  const [actorDraft, setActorDraft] = useState(actor);
  const [actionDraft, setActionDraft] = useState(action);
  const [objectDraft, setObjectDraft] = useState(objectId);
  const [fromDraft, setFromDraft] = useState(from);
  const [toDraft, setToDraft] = useState(to);
  const cursor = params.get("audit_cursor") ?? "";
  const trail = useMemo(() => {
    try {
      const parsed: unknown = JSON.parse(params.get("audit_trail") ?? "[]");
      return Array.isArray(parsed) && parsed.every((item) => typeof item === "string")
        ? parsed
        : [];
    } catch {
      return [];
    }
  }, [params]);
  const path = useMemo(() => {
    if (!merchant) return null;
    const query = new URLSearchParams();
    if (actor) query.set("actor", actor);
    if (action) query.set("action", action);
    if (objectId) query.set("object_id", objectId);
    if (from) query.set("from", from);
    if (to) query.set("to", to);
    if (cursor) query.set("cursor", cursor);
    return `${merchantPath(merchant.merchant_id, "audit")}${query.size ? `?${query}` : ""}`;
  }, [action, actor, cursor, from, merchant, objectId, to]);
  const data = useLiveApiData<Page<AuditRecord>>(path, revision);

  function apply() {
    update({
      actor: actorDraft.trim() || null,
      action: actionDraft.trim() || null,
      object_id: objectDraft.trim() || null,
      audit_from: fromDraft || null,
      audit_to: toDraft || null,
      audit_cursor: null,
      audit_trail: null,
    });
  }
  function nextPage(next: string) {
    update({ audit_cursor: next, audit_trail: JSON.stringify([...trail, cursor]) });
  }
  function previousPage() {
    const previous = trail.at(-1) ?? "";
    update({ audit_cursor: previous || null, audit_trail: JSON.stringify(trail.slice(0, -1)) });
  }

  return (
    <section className="dashboard-section">
      <h2>Audit history</h2>
      <p>Actor, action, object and correlation identifiers are retained with redacted details.</p>
      <div className="filter-row" aria-label="Audit filters">
        <TextField
          label="Actor ID"
          value={actorDraft}
          onChange={(event) => setActorDraft(event.target.value)}
        />
        <TextField
          label="Action"
          value={actionDraft}
          onChange={(event) => setActionDraft(event.target.value)}
        />
        <TextField
          label="Object ID"
          value={objectDraft}
          onChange={(event) => setObjectDraft(event.target.value)}
        />
        <TextField
          label="From (UTC)"
          value={fromDraft}
          onChange={(event) => setFromDraft(event.target.value)}
          placeholder="2026-12-01T00:00:00Z"
        />
        <TextField
          label="To (UTC, exclusive)"
          value={toDraft}
          onChange={(event) => setToDraft(event.target.value)}
          placeholder="2026-12-23T00:00:00Z"
        />
        <button className="button button-secondary" type="button" onClick={apply}>
          Apply audit filters
        </button>
        <button
          className="text-button"
          type="button"
          onClick={() => {
            setActorDraft("");
            setActionDraft("");
            setObjectDraft("");
            setFromDraft("");
            setToDraft("");
            update({
              actor: null,
              action: null,
              object_id: null,
              audit_from: null,
              audit_to: null,
              audit_cursor: null,
              audit_trail: null,
            });
          }}
        >
          Clear filters
        </button>
      </div>
      <ErrorMessage error={data.error} title="Audit history unavailable" />
      <DataTable
        caption="Audit records"
        rows={data.data?.items ?? []}
        loading={data.loading}
        error={data.error?.message}
        empty="No audit records match these filters."
        columns={[
          { key: "at", title: "Time", render: (item) => <UtcTime value={item.at} /> },
          {
            key: "actor",
            title: "Actor",
            render: (item) => (
              <>
                {item.actor.name}
                <br />
                <code>{item.actor.id}</code>
              </>
            ),
          },
          { key: "action", title: "Action", render: (item) => item.action },
          {
            key: "object",
            title: "Object",
            render: (item) => (
              <>
                {item.object_type}
                <br />
                <code className="wrap-id">{item.object_id}</code>
              </>
            ),
          },
          { key: "reason", title: "Reason", render: (item) => item.reason ?? "—" },
          {
            key: "correlation",
            title: "Correlation",
            render: (item) => <code className="wrap-id">{item.correlation_id}</code>,
          },
          {
            key: "details",
            title: "Redacted details",
            render: (item) => <code className="wrap-id">{JSON.stringify(item.details)}</code>,
          },
        ]}
      />
      <div className="pagination">
        <button
          className="button button-secondary"
          type="button"
          disabled={!trail.length}
          onClick={previousPage}
        >
          Previous page
        </button>
        <span>
          {data.data?.next_cursor ? "More audit records available" : "End of audit history"}
        </span>
        <button
          className="button"
          type="button"
          disabled={!data.data?.next_cursor || data.loading}
          onClick={() => data.data?.next_cursor && nextPage(data.data.next_cursor)}
        >
          Next page
        </button>
      </div>
    </section>
  );
}

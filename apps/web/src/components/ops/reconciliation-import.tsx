"use client";

import { useEffect, useState } from "react";
import { ApiError, apiRequest, apiRequestWithMeta } from "@/lib/api-client";
import { merchantPath, useAddressQuery, useIntentKey, useLiveApiData } from "@/lib/data-hooks";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { Button, DisabledReason, displayLabel, TextField } from "@/components/ui";
import type { ImportJob, StatementPreview } from "@/lib/api-types";
import type { components } from "@/lib/openapi";

type ImportBody = components["schemas"]["StatementImportRequest"];

function wholeNumber(text: string): number | null {
  const value = Number(text);
  return /^-?\d+$/.test(text.trim()) && Number.isSafeInteger(value) ? value : null;
}

const savedImportKey = (merchantId: string, importId: string) =>
  `lf-statement-import:${merchantId}:${importId}`;

function readSavedImport(key: string): { idempotencyKey: string; body: ImportBody } | null {
  try {
    return JSON.parse(window.sessionStorage.getItem(key) ?? "null");
  } catch {
    return null;
  }
}

export function ReconciliationImport({
  onImported,
}: {
  onImported: (statementId: string, existing: boolean) => void;
}) {
  const { merchant, csrfToken, hasPermission, session } = useSessionContext();
  const { revision: liveRevision } = useLiveStatus();
  const { params: address, update } = useAddressQuery();
  const [jobRefresh, setJobRefresh] = useState(0);
  const importId = address.get("import_id") ?? "";
  const importJob = useLiveApiData<ImportJob>(
    merchant && importId
      ? merchantPath(merchant.merchant_id, `statement-imports/${encodeURIComponent(importId)}`)
      : null,
    liveRevision + jobRefresh,
  );
  const [source, setSource] = useState<"simulator" | "csv">("simulator");
  const [periodStart, setPeriodStart] = useState("");
  const [periodEnd, setPeriodEnd] = useState("");
  const [revision, setRevision] = useState("");
  const [identifier, setIdentifier] = useState("");
  const [opening, setOpening] = useState("");
  const [closing, setClosing] = useState("");
  const [csv, setCsv] = useState("");
  const [fileName, setFileName] = useState("");
  const [preview, setPreview] = useState<StatementPreview | null>(null);
  const [pending, setPending] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const intent = useIntentKey();
  const writable = session.session_kind === "standard" && hasPermission("statements.import");

  useEffect(() => {
    if (importJob.data?.status !== "imported" || !importJob.data.statement_id || !merchant) return;
    window.sessionStorage.removeItem(
      savedImportKey(merchant.merchant_id, importJob.data.import_id),
    );
    // Without this, Back returns to the finished job and sends the user forward again.
    update({ import_id: null }, "replace");
    onImported(importJob.data.statement_id, importJob.data.existing);
  }, [importJob.data, merchant, onImported, update]);

  function edited() {
    intent.edited();
    setPreview(null);
    setFeedback("");
  }

  function payload(): ImportBody | null {
    const version = wholeNumber(revision);
    if (!periodStart || !periodEnd) return null;
    if (revision.trim() && (version === null || version < 1)) return null;
    if (source === "simulator")
      return {
        source,
        period_start: periodStart,
        period_end: periodEnd,
        revision: version ?? undefined,
      };
    const open = wholeNumber(opening);
    const close = wholeNumber(closing);
    if (!identifier.trim() || version === null || open === null || close === null || !csv)
      return null;
    return {
      source,
      statement_identifier: identifier.trim(),
      revision: version,
      currency: "GBP",
      opening_balance_minor: open,
      closing_balance_minor: close,
      period_start: periodStart,
      period_end: periodEnd,
      csv,
    };
  }

  async function previewImport() {
    if (!merchant || !payload() || !writable || pending) return;
    setPending(true);
    setError(null);
    setFeedback("");
    try {
      const result = await apiRequest<StatementPreview>(
        `${merchantPath(merchant.merchant_id, "statements/import")}?dry_run=true`,
        { method: "POST", body: payload(), csrfToken },
      );
      setPreview(result);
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

  function retryImport() {
    if (!merchant || !importId) return;
    const saved = readSavedImport(savedImportKey(merchant.merchant_id, importId));
    if (saved) return submitImport(saved.body, saved.idempotencyKey);
    setFeedback(
      "This browser tab no longer holds the original request. Preview the statement and import it again.",
    );
  }

  function importPreviewed() {
    const body = payload();
    if (body && preview?.valid) return submitImport(body, intent.getIntent().idempotencyKey);
  }

  async function submitImport(body: ImportBody, idempotencyKey: string) {
    if (!merchant || !writable || pending) return;
    setPending(true);
    setError(null);
    setFeedback("");
    try {
      const result = await apiRequestWithMeta<ImportJob>(
        `/v1/merchants/${encodeURIComponent(merchant.merchant_id)}/statements/import`,
        {
          method: "POST",
          body,
          csrfToken,
          intent: { idempotencyKey },
        },
      );
      try {
        window.sessionStorage.setItem(
          savedImportKey(merchant.merchant_id, result.data.import_id),
          JSON.stringify({ idempotencyKey, body }),
        );
      } catch {
        // Storage is full: the import still runs, only the retry button needs a new preview.
      }
      update({ import_id: result.data.import_id });
      setJobRefresh((value) => value + 1);
      setFeedback(
        `HTTP ${result.status}: import job ${result.data.import_id} is ${result.data.status}.`,
      );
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
    <section className="ops-panel" aria-labelledby="statement-import-heading">
      <h2 id="statement-import-heading">Import a statement</h2>
      <p>
        Preview validates the file without storing it. An import creates an immutable statement
        version.
      </p>
      {importId ? (
        <section className="preview-result" aria-label="Statement import job" aria-live="polite">
          <h3>Import job</h3>
          {importJob.loading && !importJob.data ? <p role="status">Loading import job…</p> : null}
          {importJob.error ? (
            <p className="error-state" role="alert">
              Import job unavailable: {importJob.error.message}
            </p>
          ) : null}
          {importJob.data ? (
            <>
              <p>
                Job {importJob.data.import_id} is {importJob.data.status}
                {importJob.data.existing ? " (already imported content)" : ""}.
              </p>
              {importJob.data.status === "rejected" && importJob.data.errors.length ? (
                <ul aria-label="Import row errors">
                  {importJob.data.errors.map((item, index) => (
                    <li key={`${item.code}-${item.row ?? index}`}>
                      {item.row ? `Row ${item.row}: ` : ""}
                      {item.message} ({displayLabel(item.code)})
                    </li>
                  ))}
                </ul>
              ) : null}
              {importJob.data.status === "failed" ? (
                <>
                  <p role="status">
                    The import job failed. Retry this request with its original idempotency key.
                  </p>
                  <Button type="button" disabled={!writable || pending} onClick={retryImport}>
                    Retry import job
                  </Button>
                </>
              ) : null}
            </>
          ) : null}
        </section>
      ) : null}
      {!writable && session.session_kind === "standard" ? (
        <DisabledReason reason="Your session does not have statements.import permission." />
      ) : null}
      {session.session_kind === "showcase" ? (
        <DisabledReason reason="Read-only showcase sessions cannot import statements." />
      ) : (
        <>
          <div className="filter-row">
            <label className="field" htmlFor="statement-source">
              <span>Source</span>
              <select
                id="statement-source"
                value={source}
                disabled={!writable}
                onChange={(event) => {
                  setSource(event.target.value as "simulator" | "csv");
                  edited();
                }}
              >
                <option value="simulator">Simulator period</option>
                <option value="csv">CSV file</option>
              </select>
            </label>
          </div>
          <div className="ops-form">
            <TextField
              label="Period start (UTC, inclusive)"
              value={periodStart}
              onChange={(event) => {
                setPeriodStart(event.target.value);
                edited();
              }}
              placeholder="2026-01-15T00:00:00Z"
              disabled={!writable}
            />
            <TextField
              label="Period end (UTC, exclusive)"
              value={periodEnd}
              onChange={(event) => {
                setPeriodEnd(event.target.value);
                edited();
              }}
              placeholder="2026-01-16T00:00:00Z"
              disabled={!writable}
            />
            <TextField
              label="Revision (optional for simulator)"
              inputMode="numeric"
              value={revision}
              onChange={(event) => {
                setRevision(event.target.value);
                edited();
              }}
              disabled={!writable}
            />
            {source === "csv" ? (
              <>
                <TextField
                  label="Statement identifier"
                  value={identifier}
                  onChange={(event) => {
                    setIdentifier(event.target.value);
                    edited();
                  }}
                  disabled={!writable}
                  maxLength={200}
                />
                <TextField
                  label="Opening balance (pence)"
                  inputMode="numeric"
                  value={opening}
                  onChange={(event) => {
                    setOpening(event.target.value);
                    edited();
                  }}
                  disabled={!writable}
                />
                <TextField
                  label="Closing balance (pence)"
                  inputMode="numeric"
                  value={closing}
                  onChange={(event) => {
                    setClosing(event.target.value);
                    edited();
                  }}
                  disabled={!writable}
                />
                <label className="field" htmlFor="statement-csv">
                  <span>CSV file (UTF-8, 1 MiB maximum)</span>
                  <input
                    id="statement-csv"
                    type="file"
                    accept=".csv,text/csv"
                    disabled={!writable}
                    onChange={async (event) => {
                      const file = event.currentTarget.files?.[0];
                      setCsv("");
                      setFileName("");
                      edited();
                      if (!file) return;
                      if (file.size > 1_048_576) {
                        setError(
                          new ApiError(
                            422,
                            "file_too_large",
                            "CSV files must be at most 1 MiB.",
                            "",
                          ),
                        );
                        return;
                      }
                      setCsv(await file.text());
                      setFileName(file.name);
                    }}
                  />
                  {fileName ? (
                    <small>{fileName}</small>
                  ) : (
                    <small>The file is read in this browser and sent as CSV text.</small>
                  )}
                </label>
              </>
            ) : null}
            <Button
              type="button"
              className="button-secondary"
              disabled={!writable || pending || !payload()}
              onClick={previewImport}
            >
              {pending ? "Checking…" : "Preview statement"}
            </Button>
            {writable && !payload() ? (
              <DisabledReason
                reason={
                  source === "csv"
                    ? "Fill in the period, revision, identifier and both balances, and choose a file. Revision and balances are whole numbers."
                    : "Fill in the period. A revision, if given, is a whole number from 1."
                }
              />
            ) : null}
            {error ? (
              <p className="error-state" role="alert">
                HTTP {error.status}: {error.message}
                {error.correlationId ? ` Reference: ${error.correlationId}` : ""}
              </p>
            ) : null}
            {preview ? (
              <section className="preview-result" aria-label="Statement preview" aria-live="polite">
                <h3>{preview.valid ? "Preview is valid" : "Preview has row errors"}</h3>
                {preview.summary ? (
                  <p>
                    {preview.summary.line_count} lines; opening{" "}
                    {preview.summary.opening_balance_minor} pence; line total{" "}
                    {preview.summary.lines_total_minor} pence; closing{" "}
                    {preview.summary.closing_balance_minor} pence.
                  </p>
                ) : null}
                {preview.errors.length ? (
                  <ul>
                    {preview.errors.map((item, index) => (
                      <li key={`${item.code}-${item.row ?? index}`}>
                        {item.row ? `Row ${item.row}: ` : ""}
                        {item.message} ({displayLabel(item.code)})
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p>No row errors returned.</p>
                )}
              </section>
            ) : null}
            {preview?.valid ? (
              <Button type="button" disabled={!writable || pending} onClick={importPreviewed}>
                {pending ? "Importing…" : "Import this version"}
              </Button>
            ) : null}
            {feedback ? (
              <p role="status" className="action-feedback">
                {feedback}
              </p>
            ) : null}
          </div>
        </>
      )}
    </section>
  );
}

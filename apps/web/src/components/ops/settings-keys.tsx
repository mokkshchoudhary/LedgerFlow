"use client";

import { useState } from "react";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import { ErrorMessage, UtcTime } from "@/components/dashboard";
import { Button, DataTable, Dialog, TextField } from "@/components/ui";
import type { ApiKey, Page } from "@/lib/api-types";

type KeyAction =
  { kind: "create"; label: string; scopes: string[] } | { kind: "rotate" | "revoke"; key: ApiKey };
const scopeChoices = [
  "read",
  "payments.create",
  "refunds.request",
  "payouts.request",
  "statements.import",
];

export function SettingsKeys() {
  const { merchant, csrfToken, session, hasPermission } = useSessionContext();
  const { revision } = useLiveStatus();
  const [refresh, setRefresh] = useState(0);
  const [label, setLabel] = useState("");
  const [scopes, setScopes] = useState<string[]>(["read"]);
  const [action, setAction] = useState<KeyAction | null>(null);
  const [secret, setSecret] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const [feedback, setFeedback] = useState("");
  const [pending, setPending] = useState(false);
  const intent = useIntentKey();
  const permitted = session.session_kind === "standard" && hasPermission("keys.manage");
  const data = useLiveApiData<Page<ApiKey>>(
    permitted && merchant ? merchantPath(merchant.merchant_id, "api-keys") : null,
    revision + refresh,
  );

  async function confirmAction() {
    if (!merchant || !action || !permitted || pending) return;
    setPending(true);
    setError(null);
    setFeedback("");
    try {
      if (action.kind === "create") {
        const result = await apiRequestWithMeta<ApiKey>(
          merchantPath(merchant.merchant_id, "api-keys"),
          {
            method: "POST",
            body: { label: action.label, scopes: action.scopes },
            csrfToken,
            intent: intent.getIntent(),
          },
        );
        setSecret(result.data.secret ?? "");
        setFeedback(
          `HTTP ${result.status}: key created. Copy the secret now; it will not be fetched again.`,
        );
      } else if (action.kind === "rotate") {
        const result = await apiRequestWithMeta<ApiKey>(
          merchantPath(
            merchant.merchant_id,
            `api-keys/${encodeURIComponent(action.key.id)}/rotate`,
          ),
          { method: "POST", csrfToken, intent: intent.getIntent() },
        );
        setSecret(result.data.secret ?? "");
        setFeedback(
          `HTTP ${result.status}: key rotated. Copy the new secret now; it will not be fetched again.`,
        );
      } else {
        const result = await apiRequestWithMeta<{ status?: string }>(
          merchantPath(
            merchant.merchant_id,
            `api-keys/${encodeURIComponent(action.key.id)}/revoke`,
          ),
          { method: "POST", csrfToken, intent: intent.getIntent() },
        );
        setFeedback(`HTTP ${result.status}: key revoked.`);
      }
      setAction(null);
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

  if (!permitted) return null;
  return (
    <section className="dashboard-section">
      <h2>API keys</h2>
      <p>
        Secrets are returned once and kept in page memory only. Closing the secret panel clears it.
      </p>
      <ErrorMessage error={data.error} title="API keys unavailable" />
      <DataTable
        caption="Merchant API keys"
        rows={data.data?.items ?? []}
        loading={data.loading}
        error={data.error?.message}
        columns={[
          { key: "label", title: "Label", render: (key) => key.label },
          { key: "prefix", title: "Prefix", render: (key) => <code>{key.prefix}</code> },
          { key: "scopes", title: "Scopes", render: (key) => key.scopes.join(", ") },
          { key: "created", title: "Created", render: (key) => <UtcTime value={key.created_at} /> },
          {
            key: "status",
            title: "Status",
            render: (key) =>
              key.revoked_at ? (
                <>
                  Revoked <UtcTime value={key.revoked_at} />
                </>
              ) : (
                "Active"
              ),
          },
          {
            key: "actions",
            title: "Actions",
            render: (key) => (
              <div className="inline-actions">
                <Button
                  type="button"
                  className="button-secondary"
                  disabled={Boolean(key.revoked_at)}
                  onClick={() => {
                    intent.edited();
                    setAction({ kind: "rotate", key });
                  }}
                >
                  Rotate
                </Button>
                <Button
                  type="button"
                  className="button-secondary"
                  disabled={Boolean(key.revoked_at)}
                  onClick={() => {
                    intent.edited();
                    setAction({ kind: "revoke", key });
                  }}
                >
                  Revoke
                </Button>
              </div>
            ),
          },
        ]}
      />
      <form
        className="ops-form"
        onSubmit={(event) => {
          event.preventDefault();
          if (!label.trim() || !scopes.length) return;
          intent.edited();
          setAction({ kind: "create", label: label.trim(), scopes });
        }}
      >
        <TextField
          label="New key label"
          value={label}
          maxLength={120}
          onChange={(event) => {
            setLabel(event.target.value);
            intent.edited();
          }}
        />
        <fieldset className="field key-scopes">
          <legend>Key scopes</legend>
          {scopeChoices.map((scope) => (
            <label key={scope}>
              <input
                type="checkbox"
                checked={scopes.includes(scope)}
                onChange={(event) => {
                  setScopes((current) =>
                    event.target.checked
                      ? [...current, scope]
                      : current.filter((item) => item !== scope),
                  );
                  intent.edited();
                }}
              />{" "}
              {scope}
            </label>
          ))}
        </fieldset>
        <Button type="submit" disabled={!label.trim() || !scopes.length}>
          Review new key
        </Button>
      </form>
      {secret ? (
        <section className="secret-panel" aria-label="New API key secret">
          <strong>Secret · shown once</strong>
          <code>{secret}</code>
          <Button
            type="button"
            className="button-secondary"
            onClick={() => void navigator.clipboard.writeText(secret)}
          >
            Copy secret
          </Button>
          <Button type="button" className="button-secondary" onClick={() => setSecret("")}>
            Close and clear
          </Button>
        </section>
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
      <Dialog open={Boolean(action)} title="Confirm API key change" onClose={() => setAction(null)}>
        {action ? (
          <>
            <p>
              {action.kind === "create"
                ? `Create “${action.label}” with scopes ${action.scopes.join(", ")}.`
                : action.kind === "rotate"
                  ? `Rotate ${action.key.label}. The old secret is replaced.`
                  : `Revoke ${action.key.label}. This action cannot be undone.`}
            </p>
            <div className="dialog-actions">
              <Button type="button" disabled={pending} onClick={confirmAction}>
                {pending
                  ? "Saving…"
                  : action.kind === "create"
                    ? "Create key"
                    : action.kind === "rotate"
                      ? "Confirm rotation"
                      : "Confirm revocation"}
              </Button>
              <Button type="button" className="button-secondary" onClick={() => setAction(null)}>
                Cancel
              </Button>
            </div>
          </>
        ) : null}
      </Dialog>
    </section>
  );
}

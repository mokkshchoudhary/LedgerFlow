"use client";

import { useState } from "react";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { ApiError, apiRequestWithMeta } from "@/lib/api-client";
import { useIntentKey, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import { ErrorMessage, UtcTime } from "@/components/dashboard";
import { Button, DataTable, Dialog, DisabledReason, Select, TextField } from "@/components/ui";
import type { Member, Page } from "@/lib/api-types";

type MemberAction =
  | { kind: "add"; username: string; role: string }
  | { kind: "role"; member: Member; role: string }
  | { kind: "remove"; member: Member };
const roles = ["owner", "operator", "reviewer", "viewer"];

export function SettingsMembers() {
  const { merchant, csrfToken, session, hasPermission } = useSessionContext();
  const { revision } = useLiveStatus();
  const [refresh, setRefresh] = useState(0);
  const [username, setUsername] = useState("");
  const [role, setRole] = useState("operator");
  const [action, setAction] = useState<MemberAction | null>(null);
  const [initialPassword, setInitialPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [feedback, setFeedback] = useState("");
  const intent = useIntentKey();
  const data = useLiveApiData<Page<Member>>(
    merchant ? merchantPath(merchant.merchant_id, "members") : null,
    revision + refresh,
  );
  const writable = session.session_kind === "standard" && hasPermission("members.manage");
  const members = data.data?.items ?? [];
  const ownerCount = members.filter((member) => member.role === "owner").length;
  const actionTarget = action && action.kind !== "add" ? action.member : null;
  const lastOwner = actionTarget?.role === "owner" && ownerCount <= 1;

  async function confirmAction() {
    if (
      !merchant ||
      !action ||
      !writable ||
      pending ||
      (action.kind === "remove" && action.member.role === "owner" && ownerCount <= 1)
    )
      return;
    setPending(true);
    setError(null);
    setFeedback("");
    try {
      if (action.kind === "add") {
        const response = await apiRequestWithMeta<Member & { initial_password?: string }>(
          merchantPath(merchant.merchant_id, "members"),
          {
            method: "POST",
            body: { username: action.username, role: action.role },
            csrfToken,
            intent: intent.getIntent(),
          },
        );
        setInitialPassword(response.data.initial_password ?? "");
        setFeedback(`HTTP ${response.status}: member added.`);
      } else if (action.kind === "role") {
        const response = await apiRequestWithMeta<Member>(
          merchantPath(
            merchant.merchant_id,
            `members/${encodeURIComponent(action.member.user_id)}`,
          ),
          { method: "PATCH", body: { role: action.role }, csrfToken, intent: intent.getIntent() },
        );
        setFeedback(`HTTP ${response.status}: role updated for ${response.data.username}.`);
      } else {
        const response = await apiRequestWithMeta<{ status?: string }>(
          merchantPath(
            merchant.merchant_id,
            `members/${encodeURIComponent(action.member.user_id)}`,
          ),
          { method: "DELETE", csrfToken, intent: intent.getIntent() },
        );
        setFeedback(`HTTP ${response.status}: member removed.`);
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

  return (
    <section className="dashboard-section">
      <h2>Members and roles</h2>
      {!writable ? (
        <DisabledReason
          reason={
            session.session_kind === "showcase"
              ? "Read-only showcase sessions cannot manage members."
              : "Your session does not have members.manage permission."
          }
        />
      ) : null}
      <ErrorMessage error={data.error} title="Members unavailable" />
      <DataTable
        caption="Merchant members"
        rows={members}
        loading={data.loading}
        error={data.error?.message}
        columns={[
          { key: "username", title: "Username", render: (member) => member.username },
          { key: "role", title: "Role", render: (member) => member.role },
          {
            key: "added",
            title: "Added",
            render: (member) => <UtcTime value={member.created_at} />,
          },
          {
            key: "actions",
            title: "Actions",
            render: (member) =>
              writable ? (
                <div className="inline-actions">
                  <label className="field">
                    <span className="sr-only">Role for {member.username}</span>
                    <select
                      aria-label={`Role for ${member.username}`}
                      defaultValue={member.role}
                      onChange={(event) => {
                        intent.edited();
                        setAction({ kind: "role", member, role: event.target.value });
                      }}
                    >
                      <option value={member.role} disabled>
                        {member.role}
                      </option>
                      {roles
                        .filter((item) => item !== member.role)
                        .map((item) => (
                          <option key={item} value={item}>
                            {item}
                          </option>
                        ))}
                    </select>
                  </label>
                  <Button
                    className="button-secondary"
                    type="button"
                    disabled={member.role === "owner" && ownerCount <= 1}
                    title={
                      member.role === "owner" && ownerCount <= 1
                        ? "The last owner cannot be removed."
                        : undefined
                    }
                    onClick={() => {
                      intent.edited();
                      setAction({ kind: "remove", member });
                    }}
                  >
                    Remove
                  </Button>
                  {member.role === "owner" && ownerCount <= 1 ? (
                    <span className="disabled-reason">
                      The last owner cannot be removed or demoted.
                    </span>
                  ) : null}
                </div>
              ) : (
                "No management controls"
              ),
          },
        ]}
      />
      {writable ? (
        <form
          className="ops-form"
          onSubmit={(event) => {
            event.preventDefault();
            if (!username.trim()) return;
            intent.edited();
            setAction({ kind: "add", username: username.trim(), role });
          }}
        >
          <TextField
            label="Add existing or new user"
            value={username}
            maxLength={120}
            onChange={(event) => {
              setUsername(event.target.value);
              intent.edited();
            }}
          />
          <Select
            label="Role for new member"
            value={role}
            onChange={(event) => {
              setRole(event.target.value);
              intent.edited();
            }}
          >
            {roles.map((item) => (
              <option key={item} value={item}>
                {item}
              </option>
            ))}
          </Select>
          <Button type="submit" disabled={!username.trim()}>
            Review member change
          </Button>
        </form>
      ) : null}
      {initialPassword ? (
        <section className="secret-panel" aria-label="Initial password">
          <strong>Initial password · shown once</strong>
          <code>{initialPassword}</code>
          <Button
            type="button"
            className="button-secondary"
            onClick={() => void navigator.clipboard.writeText(initialPassword)}
          >
            Copy initial password
          </Button>
          <Button type="button" className="button-secondary" onClick={() => setInitialPassword("")}>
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
      <Dialog open={Boolean(action)} title="Confirm member change" onClose={() => setAction(null)}>
        {action ? (
          <>
            <p>
              {action.kind === "add"
                ? `Add ${action.username} as ${action.role}. A new account password is shown once if the user is created.`
                : action.kind === "role"
                  ? `Change ${action.member.username} to ${action.role}.`
                  : `Remove ${action.member.username} from this merchant.`}
            </p>
            {lastOwner ? (
              <p className="notice-warning">The last owner cannot be removed or demoted.</p>
            ) : null}
            <div className="dialog-actions">
              <Button
                type="button"
                disabled={pending || Boolean(lastOwner)}
                onClick={confirmAction}
              >
                {pending ? "Saving…" : "Confirm change"}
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

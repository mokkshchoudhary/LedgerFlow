"use client";

import Link from "next/link";
import { PageHeading } from "@/components/dashboard";
import { useSessionContext } from "@/components/session-provider";
import { SettingsAudit } from "@/components/ops/settings-audit";
import { SettingsKeys } from "@/components/ops/settings-keys";
import { SettingsMembers } from "@/components/ops/settings-members";
import { useAddressQuery } from "@/lib/data-hooks";

const tabs = ["members", "keys", "audit"] as const;
type Tab = (typeof tabs)[number];

export default function SettingsPage() {
  const { merchant, hasPermission, session } = useSessionContext();
  const { params } = useAddressQuery();
  const requested = params.get("tab");
  const canOpenKeys = hasPermission("keys.manage");
  const tab: Tab =
    tabs.includes(requested as Tab) && (requested !== "keys" || canOpenKeys)
      ? (requested as Tab)
      : "members";
  return (
    <>
      <PageHeading
        title="Settings"
        subtitle="Manage merchant access and inspect the redacted audit history."
      />
      {session.session_kind === "showcase" ? (
        <span className="readonly-label">
          Read-only showcase · mutation controls are unavailable
        </span>
      ) : null}
      <nav className="settings-tabs" aria-label="Settings sections">
        <Link
          href={`/m/${merchant?.merchant_id}/settings?tab=members`}
          aria-current={tab === "members" ? "page" : undefined}
        >
          Members and roles
        </Link>
        {canOpenKeys ? (
          <Link
            href={`/m/${merchant?.merchant_id}/settings?tab=keys`}
            aria-current={tab === "keys" ? "page" : undefined}
          >
            API keys
          </Link>
        ) : null}
        <Link
          href={`/m/${merchant?.merchant_id}/settings?tab=audit`}
          aria-current={tab === "audit" ? "page" : undefined}
        >
          Audit history
        </Link>
      </nav>
      {tab === "members" ? <SettingsMembers /> : null}
      {tab === "keys" ? <SettingsKeys /> : null}
      {tab === "audit" ? <SettingsAudit /> : null}
      {!hasPermission("members.manage") && !hasPermission("keys.manage") ? (
        <p className="data-as-of">
          Member and credential management requires an owner or another authorised manager.
        </p>
      ) : null}
    </>
  );
}

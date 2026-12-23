"use client";

import { useParams } from "next/navigation";
import { ActivityDeadLetters } from "@/components/ops/activity-dead-letters";
import { ActivityHealthPanel } from "@/components/ops/activity-health";
import { ErrorMessage, PageHeading, UtcTime } from "@/components/dashboard";
import { useLiveStatus, useSessionContext } from "@/components/session-provider";
import { useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type { Activity } from "@/lib/api-types";

export default function ActivityPage() {
  const params = useParams<{ merchantId: string }>();
  const { merchant } = useSessionContext();
  const { status, revision } = useLiveStatus();
  const path = merchant ? merchantPath(merchant.merchant_id, "activity") : null;
  const activity = useLiveApiData<Activity>(path, revision);

  return (
    <>
      <PageHeading
        title="System activity"
        subtitle="Inspect delivery health and unresolved operation outcomes without treating message status as money movement."
      />
      <p className="data-as-of">
        Connection: <strong>{status}</strong>
        {activity.data ? (
          <>
            {" "}
            · Snapshot as of <UtcTime value={activity.data.as_of} />
          </>
        ) : null}
      </p>
      <ErrorMessage error={activity.error} title="Activity snapshot unavailable" />
      {activity.loading && !activity.data ? <p role="status">Loading system activity…</p> : null}
      {activity.data && merchant ? (
        <ActivityHealthPanel activity={activity.data} merchantId={merchant.merchant_id} />
      ) : null}
      <ActivityDeadLetters key={params.merchantId} />
    </>
  );
}

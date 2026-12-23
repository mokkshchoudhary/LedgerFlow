"use client";

import { useEffect, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import { ErrorMessage } from "@/components/dashboard";
import { ApiError, apiRequest } from "@/lib/api-client";
import { useSessionContext } from "@/components/session-provider";
import { merchantPath } from "@/lib/data-hooks";
import type { Refund } from "@/lib/api-types";

export default function RefundRecordRedirect() {
  const params = useParams<{ merchantId: string; id: string }>();
  const router = useRouter();
  const { merchant } = useSessionContext();
  const [error, setError] = useState<ApiError>();
  useEffect(() => {
    if (!merchant) return;
    const controller = new AbortController();
    apiRequest<Refund>(
      merchantPath(merchant.merchant_id, `refunds/${encodeURIComponent(params.id)}`),
      { signal: controller.signal },
    )
      .then((refund) => {
        if (!controller.signal.aborted)
          router.replace(
            `/m/${encodeURIComponent(merchant.merchant_id)}/payments/${encodeURIComponent(refund.payment_id)}`,
          );
      })
      .catch((caught: unknown) => {
        if (!controller.signal.aborted)
          setError(
            caught instanceof ApiError
              ? caught
              : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
          );
      });
    return () => controller.abort();
  }, [merchant, params.id, router]);
  return (
    <section className="dashboard-section">
      {error ? (
        <ErrorMessage error={error} title="Refund could not be opened" />
      ) : (
        <p role="status">Opening the payment that contains this refund…</p>
      )}
    </section>
  );
}

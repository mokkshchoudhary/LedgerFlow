"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { useSessionContext } from "@/components/session-provider";

export default function HomeRedirect() {
  const router = useRouter();
  const { session } = useSessionContext();
  useEffect(() => {
    if (!session.memberships.length) return;
    let chosen = session.memberships[0];
    try {
      const previous = localStorage.getItem("lf-last-merchant");
      chosen = session.memberships.find((item) => item.merchant_id === previous) ?? chosen;
    } catch {
      /* Storage is optional; the first assigned merchant is still usable. */
    }
    router.replace(`/m/${encodeURIComponent(chosen.merchant_id)}/overview`);
  }, [router, session]);
  return (
    <section className="page-heading">
      <div>
        <p className="eyebrow">PAYMENT OPERATIONS</p>
        <h1>Opening workspace</h1>
        <p className="page-subtitle">Loading your assigned merchant.</p>
      </div>
    </section>
  );
}

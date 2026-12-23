"use client";

import Link from "next/link";
import { ApiError } from "@/lib/api-client";
import { formatUtcDate } from "@/lib/dates";
import { Money } from "@/components/ui";

export function PageHeading({
  eyebrow = "PAYMENT OPERATIONS",
  title,
  subtitle,
  children,
}: {
  eyebrow?: string;
  title: string;
  subtitle?: string;
  children?: React.ReactNode;
}) {
  return (
    <div className="page-heading">
      <div>
        <p className="eyebrow">{eyebrow}</p>
        <h1>{title}</h1>
        {subtitle ? <p className="page-subtitle">{subtitle}</p> : null}
      </div>
      {children ? <div className="heading-actions">{children}</div> : null}
    </div>
  );
}

export function RecordMetric({
  label,
  minor,
  href,
  count,
  signed = false,
  unavailableReason,
}: {
  label: string;
  minor: number;
  href?: string;
  count?: number;
  signed?: boolean;
  unavailableReason?: string;
}) {
  const recordsLabel =
    count === undefined ? undefined : `${count} ${count === 1 ? "record" : "records"}`;
  const value = (
    <>
      <span className="metric-label">{label}</span>
      <strong>
        <Money minor={minor} signed={signed} />
      </strong>
      {recordsLabel ? <span className="metric-count">{recordsLabel}</span> : null}
    </>
  );
  return href ? (
    <Link className="metric-link" href={href}>
      {value}
    </Link>
  ) : (
    <div className="metric-plain">
      {value}
      {unavailableReason ? <span className="disabled-reason">{unavailableReason}</span> : null}
    </div>
  );
}

export function CountMetric({
  label,
  count,
  href,
  detail,
  unavailableReason,
}: {
  label: string;
  count: number;
  href?: string;
  detail?: string;
  unavailableReason?: string;
}) {
  const body = (
    <>
      <span className="metric-label">{label}</span>
      <strong className="count-value">{count}</strong>
      {detail ? <span className="metric-count">{detail}</span> : null}
    </>
  );
  return href ? (
    <Link className="metric-link" href={href}>
      {body}
    </Link>
  ) : (
    <div className="metric-plain">
      {body}
      {unavailableReason ? <span className="disabled-reason">{unavailableReason}</span> : null}
    </div>
  );
}

export function ErrorMessage({
  error,
  title = "Could not load records",
}: {
  error: ApiError | undefined;
  title?: string;
}) {
  if (!error) return null;
  return (
    <section className="error-state" role="alert">
      <h2>{title}</h2>
      <p>{error.message}</p>
      {error.correlationId ? (
        <p>
          Reference: <code>{error.correlationId}</code>
        </p>
      ) : null}
    </section>
  );
}

export function UtcTime({ value }: { value: string }) {
  return <time dateTime={value}>{formatUtcDate(value, "UTC")}</time>;
}

export function DashboardHref({
  merchantId,
  href,
}: {
  merchantId: string;
  href: string;
}): string | undefined {
  const encodedMerchantId = encodeURIComponent(merchantId);
  if (href.startsWith(`/m/${encodedMerchantId}/`)) {
    const path = href.slice(`/m/${encodedMerchantId}`.length);
    return /^\/(payments|refunds|payouts|ledger|reconciliation|activity|demo|settings)(?:\/[^?#]*)?(?:\?[^#]*)?$/.test(
      path,
    )
      ? href
      : undefined;
  }
  const match =
    /^\/(payments|refunds|payouts|ledger|reconciliation|activity|demo|settings)(?:\/[^?#]*)?(?:\?[^#]*)?$/.exec(
      href,
    );
  return match ? `/m/${encodeURIComponent(merchantId)}${href}` : undefined;
}

export function pluralize(count: number, singular: string, plural = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

export function merchantOptionLabel(membership: {
  merchant_name: string;
  merchant_id: string;
  is_demo_run: boolean;
}): string {
  return membership.is_demo_run
    ? `${membership.merchant_name} · demo run ${membership.merchant_id.slice(-6)}`
    : membership.merchant_name;
}

export function daysWithMovement<
  T extends {
    captured_minor: number;
    refunded_minor: number;
    paid_out_minor: number;
  },
>(days: T[]): T[] {
  return days.filter(
    (day) => day.captured_minor !== 0 || day.refunded_minor !== 0 || day.paid_out_minor !== 0,
  );
}

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DataTable, DisabledReason, displayLabel, ErrorState, StatusBadge } from "./ui";
import { DashboardHref, daysWithMovement, merchantOptionLabel, pluralize } from "./dashboard";

describe("foundation components", () => {
  it("labels statuses with text and accessible color-independent meaning", () => {
    render(<StatusBadge status="succeeded" />);
    expect(screen.getByText("Succeeded")).toBeInTheDocument();
  });
  it("shows correlation ids in error state", () => {
    render(<ErrorState message="Request failed" correlationId="cor_123" />);
    expect(screen.getByText("cor_123")).toBeInTheDocument();
  });
  it("uses human labels for ledger accounts and reconciliation reasons", () => {
    expect(displayLabel("merchant_payable")).toBe("Merchant payable");
    expect(displayLabel("platform_fee_revenue")).toBe("Platform fee revenue");
    expect(displayLabel("provider_clearing")).toBe("Processor clearing");
    expect(displayLabel("amount_mismatch")).toBe("Amount mismatch");
    expect(displayLabel("in_progress")).toBe("In progress");
  });
  it("distinguishes demo merchants, hides zero movement days, and pluralizes counts", () => {
    expect(
      merchantOptionLabel({
        merchant_name: "Willow Books",
        merchant_id: "merch_123456",
        is_demo_run: true,
      }),
    ).toBe("Willow Books · demo run 123456");
    expect(
      daysWithMovement([
        { captured_minor: 0, refunded_minor: 0, paid_out_minor: 0 },
        { captured_minor: 100, refunded_minor: 0, paid_out_minor: 0 },
      ]),
    ).toHaveLength(1);
    expect(pluralize(1, "material exception")).toBe("1 material exception");
    expect(pluralize(2, "material exception")).toBe("2 material exceptions");
    expect(
      DashboardHref({ merchantId: "mer_demo123", href: "/m/mer_demo123/payments/pay_1" }),
    ).toBe("/m/mer_demo123/payments/pay_1");
    expect(DashboardHref({ merchantId: "mer_demo123", href: "/m/mer_demo123/refunds/ref_1" })).toBe(
      "/m/mer_demo123/refunds/ref_1",
    );
  });
  it("provides a table caption and empty state", () => {
    render(
      <DataTable
        caption="Payment records"
        columns={[{ key: "order", title: "Order", render: (row: { order: string }) => row.order }]}
        rows={[]}
      />,
    );
    expect(screen.getByText("Payment records")).toBeInTheDocument();
    expect(screen.getByText("No records to show.")).toBeInTheDocument();
  });
  it("explains unavailable actions", () => {
    render(<DisabledReason reason="A reviewer must approve this request." />);
    expect(screen.getByText(/reviewer must approve/)).toBeInTheDocument();
  });
});

"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { apiRequest } from "@/lib/api-client";
import type { Membership, Session } from "@/lib/api-types";
import { ThemeToggle } from "@/components/ui";
import { useLiveStatus } from "@/components/session-provider";
import { merchantOptionLabel } from "@/components/dashboard";

const navItems = [
  { key: "overview", label: "Overview" },
  { key: "payments", label: "Payments" },
  { key: "ledger", label: "Ledger" },
  { key: "payouts", label: "Payouts" },
  { key: "reconciliation", label: "Reconciliation" },
  { key: "activity", label: "System activity" },
  { key: "demo", label: "Demo lab" },
  { key: "settings", label: "Settings" },
] as const;
const pageNames: Record<string, string> = {
  overview: "Overview",
  payments: "Payments",
  ledger: "Ledger",
  payouts: "Payouts",
  reconciliation: "Reconciliation",
  activity: "System activity",
  demo: "Demo lab",
  settings: "Settings",
};

export function AppShell({
  children,
  userName,
  merchant,
  memberships,
  sessionKind,
  csrfToken,
  onSessionChange,
}: {
  children: React.ReactNode;
  userName: string;
  merchant: Membership | null;
  memberships: Membership[];
  sessionKind: Session["session_kind"];
  csrfToken: string;
  onSessionChange: (session: Session | null) => void;
}) {
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const pathname = usePathname();
  const router = useRouter();
  const live = useLiveStatus();
  const activePage = pathname.split("/")[3] ?? "overview";
  const base = merchant ? `/m/${encodeURIComponent(merchant.merchant_id)}` : null;
  const currentMerchantId = merchant?.merchant_id;

  useEffect(() => {
    if (currentMerchantId) localStorage.setItem("lf-last-merchant", currentMerchantId);
  }, [currentMerchantId]);

  function changeMerchant(nextId: string) {
    const next = memberships.find((item) => item.merchant_id === nextId);
    if (!next) return;
    const section = pathname.split("/")[3];
    const page = section && navItems.some((item) => item.key === section) ? section : "overview";
    localStorage.setItem("lf-last-merchant", next.merchant_id);
    router.push(`/m/${encodeURIComponent(next.merchant_id)}/${page}`);
    setDrawerOpen(false);
  }

  async function signOut() {
    try {
      await apiRequest("/v1/auth/logout", { method: "POST", csrfToken });
    } catch {
      /* An expired session is already signed out. */
    }
    onSessionChange(null);
    router.replace("/login");
  }

  return (
    <div className="app-frame">
      <a className="skip-link" href="#main-content">
        Skip to main content
      </a>
      <aside className={`sidebar ${drawerOpen ? "drawer-open" : ""}`} aria-label="Main navigation">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            L
          </span>
          <span>LedgerFlow</span>
          <button className="drawer-close" onClick={() => setDrawerOpen(false)}>
            Close navigation
          </button>
        </div>
        <div className="simulation-pill">
          <span className="simulation-dot" aria-hidden="true" />
          Simulation <span className="pill-divider">·</span> GBP
        </div>
        <div className="merchant-slot">
          <label htmlFor="merchant-select">Merchant</label>
          <select
            id="merchant-select"
            value={merchant?.merchant_id ?? ""}
            disabled={!memberships.length}
            onChange={(event) => changeMerchant(event.target.value)}
          >
            <option value="" disabled>
              Select merchant
            </option>
            {memberships.map((item) => (
              <option key={item.merchant_id} value={item.merchant_id}>
                {merchantOptionLabel(item)}
              </option>
            ))}
          </select>
        </div>
        <nav aria-label="Workspace">
          <p className="nav-heading">WORKSPACE</p>
          {navItems.map((item) => {
            const href = base ? `${base}/${item.key}` : "#";
            return base ? (
              <Link
                key={item.key}
                href={href}
                aria-current={activePage === item.key ? "page" : undefined}
                onClick={() => setDrawerOpen(false)}
              >
                {item.label}
              </Link>
            ) : (
              <span key={item.key} className="nav-unavailable">
                {item.label}
              </span>
            );
          })}
        </nav>
        <div className="sidebar-footer">
          <span className="live-state" aria-live="polite">
            {live.status}
          </span>
          <p>Local simulation. No real funds move.</p>
        </div>
      </aside>
      {drawerOpen ? (
        <button
          className="drawer-scrim"
          aria-label="Close navigation"
          onClick={() => setDrawerOpen(false)}
        />
      ) : null}
      <div className="workspace">
        <header className="topbar">
          <button
            className="menu-toggle"
            onClick={() => setDrawerOpen(true)}
            aria-expanded={drawerOpen}
          >
            Menu
          </button>
          <div className="crumb">
            LedgerFlow <span>/</span> {pageNames[activePage] ?? "Payment details"}
          </div>
          <div className="user-area">
            <ThemeToggle />
            <span className="session-kind">
              {sessionKind === "showcase" ? "Read-only showcase" : (merchant?.role ?? "Session")}
            </span>
            <button
              className="user-button"
              aria-expanded={menuOpen}
              onClick={() => setMenuOpen(!menuOpen)}
            >
              {userName}
            </button>
            {menuOpen ? (
              <div className="user-menu">
                <span className="menu-label">Signed in as</span>
                <strong>{userName}</strong>
                <button onClick={signOut}>Sign out</button>
              </div>
            ) : null}
          </div>
        </header>
        <main id="main-content" tabIndex={-1}>
          {children}
        </main>
      </div>
    </div>
  );
}

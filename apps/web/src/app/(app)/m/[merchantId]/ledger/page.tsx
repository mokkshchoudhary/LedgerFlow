"use client";

import Link from "next/link";
import { useSessionContext, useLiveStatus } from "@/components/session-provider";
import { PageHeading, ErrorMessage, UtcTime } from "@/components/dashboard";
import { Button, DataTable, displayLabel, Money, Select, TextField } from "@/components/ui";
import { useAddressQuery, useLiveApiData, merchantPath } from "@/lib/data-hooks";
import type {
  Account,
  Journal,
  JournalSummary,
  Page,
  Posting,
  TrialBalance,
} from "@/lib/api-types";

function addQuery(base: string, entries: Record<string, string>) {
  const query = new URLSearchParams(entries);
  return query.size ? `${base}?${query}` : base;
}
function readTrail(raw: string | null): string[] {
  if (!raw) return [];
  try {
    const value: unknown = JSON.parse(raw);
    return Array.isArray(value) && value.every((entry) => typeof entry === "string") ? value : [];
  } catch {
    return [];
  }
}

export default function LedgerPage() {
  const { merchant } = useSessionContext();
  const { status: liveStatus, revision } = useLiveStatus();
  const { params, update } = useAddressQuery();
  const from = params.get("from") ?? "";
  const to = params.get("to") ?? "";
  const kind = params.get("kind") ?? "";
  const accountCursor = params.get("account_cursor") ?? "";
  const journalCursor = params.get("journal_cursor") ?? "";
  const accountTrail = readTrail(params.get("account_trail"));
  const journalTrail = readTrail(params.get("journal_trail"));
  const selectedJournal = params.get("journal") ?? "";
  const accountsPath = merchant ? merchantPath(merchant.merchant_id, "accounts") : null;
  const trialPath = merchant ? merchantPath(merchant.merchant_id, "trial-balance") : null;
  const accountsData = useLiveApiData<{ as_of: string; items: Account[] }>(accountsPath, revision);
  const trialData = useLiveApiData<TrialBalance>(trialPath, revision);
  const accounts = accountsData.data?.items ?? [];
  const selectedAccount = params.get("account") ?? accounts[0]?.id ?? "";
  const postingQuery: Record<string, string> = {};
  if (from) postingQuery.from = from;
  if (to) postingQuery.to = to;
  if (accountCursor) postingQuery.cursor = accountCursor;
  const postingsPath =
    merchant && selectedAccount
      ? addQuery(
          merchantPath(
            merchant.merchant_id,
            `accounts/${encodeURIComponent(selectedAccount)}/postings`,
          ),
          postingQuery,
        )
      : null;
  const postingsData = useLiveApiData<Page<Posting>>(postingsPath, revision);
  const journalQuery: Record<string, string> = {};
  if (from) journalQuery.from = from;
  if (to) journalQuery.to = to;
  if (kind) journalQuery.kind = kind;
  if (journalCursor) journalQuery.cursor = journalCursor;
  const journalsPath = merchant
    ? addQuery(merchantPath(merchant.merchant_id, "journals"), journalQuery)
    : null;
  const journalsData = useLiveApiData<Page<JournalSummary>>(journalsPath, revision);
  const journalDetailPath =
    merchant && selectedJournal
      ? merchantPath(merchant.merchant_id, `journals/${encodeURIComponent(selectedJournal)}`)
      : null;
  const journalDetailData = useLiveApiData<Journal>(journalDetailPath, revision);

  function setDate(key: string, value: string) {
    update(
      {
        [key]: value || null,
        account_cursor: null,
        account_trail: null,
        journal_cursor: null,
        journal_trail: null,
      },
      "push",
    );
  }
  function setKind(value: string) {
    update({ kind: value || null, journal_cursor: null, journal_trail: null }, "push");
  }
  function openAccount(value: string) {
    update({ account: value || null, account_cursor: null, account_trail: null }, "push");
  }
  function accountNext(nextCursor: string) {
    update(
      {
        account_cursor: nextCursor,
        account_trail: JSON.stringify([...accountTrail, accountCursor]),
      },
      "push",
    );
  }
  function accountPrevious() {
    if (!accountTrail.length) return;
    const nextTrail = accountTrail.slice(0, -1);
    update(
      {
        account_cursor: accountTrail.at(-1) || null,
        account_trail: nextTrail.length ? JSON.stringify(nextTrail) : null,
      },
      "push",
    );
  }
  function journalNext(nextCursor: string) {
    update(
      {
        journal_cursor: nextCursor,
        journal_trail: JSON.stringify([...journalTrail, journalCursor]),
      },
      "push",
    );
  }
  function journalPrevious() {
    if (!journalTrail.length) return;
    const nextTrail = journalTrail.slice(0, -1);
    update(
      {
        journal_cursor: journalTrail.at(-1) || null,
        journal_trail: nextTrail.length ? JSON.stringify(nextTrail) : null,
      },
      "push",
    );
  }
  const exportCsv = merchant
    ? `/api/lf${addQuery(merchantPath(merchant.merchant_id, "journals/export"), { format: "csv", ...(from ? { from } : {}), ...(to ? { to } : {}) })}`
    : "#";
  const exportJson = merchant
    ? `/api/lf${addQuery(merchantPath(merchant.merchant_id, "journals/export"), { format: "json", ...(from ? { from } : {}), ...(to ? { to } : {}) })}`
    : "#";

  return (
    <>
      <PageHeading
        title="Ledger"
        subtitle="Journal postings are immutable. Account balances derive from postings and are shown as of the API time."
      />
      <p className="data-as-of">
        Updates: <strong>{liveStatus}</strong>
      </p>
      <section className="dashboard-section">
        <h2>Ledger range</h2>
        <div className="filter-grid">
          <TextField
            label="From (UTC)"
            type="datetime-local"
            value={from ? from.slice(0, 16) : ""}
            onChange={(event) =>
              setDate("from", event.target.value ? `${event.target.value}:00Z` : "")
            }
          />
          <TextField
            label="To (UTC, exclusive)"
            type="datetime-local"
            value={to ? to.slice(0, 16) : ""}
            onChange={(event) =>
              setDate("to", event.target.value ? `${event.target.value}:00Z` : "")
            }
          />
          <Select
            label="Journal kind"
            value={kind}
            onChange={(event) => setKind(event.target.value)}
          >
            <option value="">All kinds</option>
            <option value="capture">Capture</option>
            <option value="refund">Refund</option>
            <option value="payout">Payout</option>
          </Select>
          <div className="export-actions">
            <span>Export selected range</span>
            <a className="button button-secondary" href={exportCsv}>
              CSV
            </a>
            <a className="button button-secondary" href={exportJson}>
              JSON
            </a>
          </div>
        </div>
      </section>

      <section className="dashboard-section">
        <div className="section-heading">
          <div>
            <h2>Accounts</h2>
            <p>Balances below are derived from posted entries.</p>
          </div>
          {accountsData.data ? (
            <span>
              As of <UtcTime value={accountsData.data.as_of} />
            </span>
          ) : null}
        </div>
        <ErrorMessage error={accountsData.error} />
        <DataTable
          caption="Ledger accounts"
          loading={accountsData.loading}
          error={accountsData.error?.message}
          rows={accounts}
          columns={[
            {
              key: "code",
              title: "Account",
              render: (account) => (
                <button
                  type="button"
                  className="text-button"
                  onClick={() => openAccount(account.id)}
                  aria-pressed={selectedAccount === account.id}
                >
                  {displayLabel(account.code)}
                </button>
              ),
            },
            { key: "type", title: "Type", render: (account) => account.account_type },
            {
              key: "debit",
              title: "Debits",
              numeric: true,
              render: (account) => <Money minor={account.debit_minor} />,
            },
            {
              key: "credit",
              title: "Credits",
              numeric: true,
              render: (account) => <Money minor={account.credit_minor} />,
            },
            {
              key: "balance",
              title: "Balance",
              numeric: true,
              render: (account) => <Money minor={account.balance_minor} signed />,
            },
          ]}
        />
        <div className="filter-inline">
          <Select
            label="Account postings"
            value={selectedAccount}
            onChange={(event) => openAccount(event.target.value)}
          >
            <option value="" disabled>
              Select an account
            </option>
            {accounts.map((account) => (
              <option key={account.id} value={account.id}>
                {displayLabel(account.code)} · {displayLabel(account.account_type)}
              </option>
            ))}
          </Select>
        </div>
      </section>

      <section className="dashboard-section">
        <h2>Account postings</h2>
        <p>Running balances are returned by the API and remain continuous across pages.</p>
        <ErrorMessage error={postingsData.error} />
        <DataTable
          caption="Selected account postings, oldest first"
          loading={postingsData.loading}
          error={postingsData.error?.message}
          rows={postingsData.data?.items ?? []}
          columns={[
            {
              key: "time",
              title: "Created",
              render: (posting) => <UtcTime value={posting.created_at} />,
            },
            {
              key: "event",
              title: "Event reference",
              render: (posting) => <code className="wrap-id">{posting.event_reference}</code>,
            },
            { key: "kind", title: "Kind", render: (posting) => posting.kind },
            { key: "side", title: "Side", render: (posting) => posting.side },
            {
              key: "amount",
              title: "Amount",
              numeric: true,
              render: (posting) => <Money minor={posting.amount_minor} />,
            },
            {
              key: "running",
              title: "Running balance",
              numeric: true,
              render: (posting) => <Money minor={posting.running_balance_minor} signed />,
            },
            {
              key: "journal",
              title: "Journal",
              render: (posting) => (
                <button
                  type="button"
                  className="text-button"
                  onClick={() => update({ journal: posting.journal_id }, "push")}
                >
                  {posting.journal_id}
                </button>
              ),
            },
          ]}
        />
        <div className="pagination">
          <Button
            type="button"
            className="button-secondary"
            disabled={!accountTrail.length}
            onClick={accountPrevious}
          >
            Previous page
          </Button>
          <span>
            {postingsData.data?.next_cursor ? "More postings available" : "End of postings"}
          </span>
          <Button
            type="button"
            disabled={!postingsData.data?.next_cursor || postingsData.loading}
            onClick={() =>
              postingsData.data?.next_cursor && accountNext(postingsData.data.next_cursor)
            }
          >
            Next page
          </Button>
        </div>
      </section>

      <section className="dashboard-section">
        <div className="section-heading">
          <div>
            <h2>Journals</h2>
            <p>Each journal contains debit and credit postings in GBP.</p>
          </div>
        </div>
        <ErrorMessage error={journalsData.error} />
        <DataTable
          caption="Journal records"
          loading={journalsData.loading}
          error={journalsData.error?.message}
          rows={journalsData.data?.items ?? []}
          columns={[
            {
              key: "time",
              title: "Created",
              render: (journal) => <UtcTime value={journal.created_at} />,
            },
            { key: "kind", title: "Kind", render: (journal) => journal.kind },
            {
              key: "event",
              title: "Event reference",
              render: (journal) => <code className="wrap-id">{journal.event_reference}</code>,
            },
            {
              key: "amount",
              title: "Total",
              numeric: true,
              render: (journal) => <Money minor={journal.total_minor} />,
            },
            {
              key: "source",
              title: "Source record",
              render: (journal) => (
                <Link
                  className="text-link"
                  href={
                    journal.source.kind === "payment"
                      ? `/m/${merchant?.merchant_id}/payments/${encodeURIComponent(journal.source.id)}`
                      : journal.source.kind === "payout"
                        ? `/m/${merchant?.merchant_id}/payouts/${encodeURIComponent(journal.source.id)}`
                        : `/m/${merchant?.merchant_id}/refunds/${encodeURIComponent(journal.source.id)}`
                  }
                >
                  Open {displayLabel(journal.source.kind)}
                </Link>
              ),
            },
            {
              key: "detail",
              title: "Postings",
              render: (journal) => (
                <button
                  className="text-button"
                  type="button"
                  onClick={() => update({ journal: journal.id }, "push")}
                >
                  View debit and credit
                </button>
              ),
            },
          ]}
        />
        <div className="pagination">
          <Button
            type="button"
            className="button-secondary"
            disabled={!journalTrail.length}
            onClick={journalPrevious}
          >
            Previous page
          </Button>
          <span>
            {journalsData.data?.next_cursor ? "More journals available" : "End of journals"}
          </span>
          <Button
            type="button"
            disabled={!journalsData.data?.next_cursor || journalsData.loading}
            onClick={() =>
              journalsData.data?.next_cursor && journalNext(journalsData.data.next_cursor)
            }
          >
            Next page
          </Button>
        </div>
      </section>
      {selectedJournal ? (
        <section className="dashboard-section">
          <div className="section-heading">
            <h2>Journal detail</h2>
            <button
              type="button"
              className="text-button"
              onClick={() => update({ journal: null }, "push")}
            >
              Close journal detail
            </button>
          </div>
          <ErrorMessage error={journalDetailData.error} />
          {journalDetailData.data ? (
            <>
              <p>
                <code className="wrap-id">{journalDetailData.data.id}</code> ·{" "}
                {displayLabel(journalDetailData.data.kind)} ·{" "}
                <UtcTime value={journalDetailData.data.created_at} />
              </p>
              <DataTable
                caption="Journal debit and credit postings"
                rows={journalDetailData.data.postings}
                columns={[
                  {
                    key: "account",
                    title: "Account",
                    render: (posting) => displayLabel(posting.account_code),
                  },
                  { key: "type", title: "Type", render: (posting) => posting.account_type },
                  {
                    key: "debit",
                    title: "Debit",
                    numeric: true,
                    render: (posting) =>
                      posting.side === "debit" ? <Money minor={posting.amount_minor} /> : "—",
                  },
                  {
                    key: "credit",
                    title: "Credit",
                    numeric: true,
                    render: (posting) =>
                      posting.side === "credit" ? <Money minor={posting.amount_minor} /> : "—",
                  },
                ]}
              />
            </>
          ) : journalDetailData.loading ? (
            <p role="status">Loading journal detail…</p>
          ) : null}
        </section>
      ) : null}

      <section className="dashboard-section">
        <h2>Trial balance</h2>
        <p>
          Compare posted clearing movements with the independent provider statement in{" "}
          <Link className="text-link" href={`/m/${merchant?.merchant_id}/reconciliation`}>
            Reconciliation
          </Link>
          .
        </p>
        <ErrorMessage error={trialData.error} />
        {trialData.data ? (
          <p
            className={
              trialData.data.balanced ? "balance-check balanced" : "balance-check unbalanced"
            }
            role="status"
          >
            {trialData.data.balanced
              ? "Balanced"
              : "Unbalanced — investigate before relying on this ledger"}
            : debit total <Money minor={trialData.data.total_debit_minor} />, credit total{" "}
            <Money minor={trialData.data.total_credit_minor} />. {trialData.data.journal_count}{" "}
            journals, {trialData.data.posting_count} postings. As of{" "}
            <UtcTime value={trialData.data.as_of} />.
          </p>
        ) : trialData.loading ? (
          <p role="status">Loading trial balance…</p>
        ) : null}
        <DataTable
          caption="Trial balance by account"
          loading={trialData.loading}
          error={trialData.error?.message}
          rows={trialData.data?.rows ?? []}
          columns={[
            { key: "code", title: "Account", render: (row) => row.code },
            { key: "type", title: "Type", render: (row) => row.account_type },
            {
              key: "debit",
              title: "Debits",
              numeric: true,
              render: (row) => <Money minor={row.debit_minor} />,
            },
            {
              key: "credit",
              title: "Credits",
              numeric: true,
              render: (row) => <Money minor={row.credit_minor} />,
            },
            {
              key: "balance",
              title: "Balance",
              numeric: true,
              render: (row) => <Money minor={row.balance_minor} signed />,
            },
          ]}
        />
      </section>
    </>
  );
}

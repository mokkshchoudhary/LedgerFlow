"use client";

import {
  useEffect,
  useRef,
  useState,
  type ButtonHTMLAttributes,
  type InputHTMLAttributes,
  type ReactNode,
  type SelectHTMLAttributes,
} from "react";
import { formatMoney } from "@/lib/money";
import { formatUtcDate } from "@/lib/dates";

export function Button({ className = "", ...props }: ButtonHTMLAttributes<HTMLButtonElement>) {
  return <button className={`button ${className}`} {...props} />;
}

export function TextField({
  label,
  hint,
  error,
  id,
  ...props
}: InputHTMLAttributes<HTMLInputElement> & { label: string; hint?: string; error?: string }) {
  const fieldId = id ?? label.toLowerCase().replace(/[^a-z0-9]+/g, "-");
  return (
    <label className="field" htmlFor={fieldId}>
      <span>{label}</span>
      <input
        id={fieldId}
        aria-invalid={Boolean(error)}
        aria-describedby={error ? `${fieldId}-error` : hint ? `${fieldId}-hint` : undefined}
        {...props}
      />
      {error ? (
        <small id={`${fieldId}-error`} className="field-error">
          {error}
        </small>
      ) : hint ? (
        <small id={`${fieldId}-hint`}>{hint}</small>
      ) : null}
    </label>
  );
}

export function MoneyField(
  props: Omit<InputHTMLAttributes<HTMLInputElement>, "type"> & {
    label: string;
    hint?: string;
    error?: string;
  },
) {
  return <TextField type="text" inputMode="decimal" autoComplete="off" {...props} />;
}

export function Select({
  label,
  id,
  children,
  ...props
}: SelectHTMLAttributes<HTMLSelectElement> & { label: string; children: ReactNode }) {
  const fieldId = id ?? label.toLowerCase().replace(/[^a-z0-9]+/g, "-");
  return (
    <label className="field" htmlFor={fieldId}>
      <span>{label}</span>
      <select id={fieldId} {...props}>
        {children}
      </select>
    </label>
  );
}

const toneMap: Record<string, string> = {
  succeeded: "positive",
  active: "positive",
  passed: "positive",
  failed: "negative",
  rejected: "negative",
  unknown: "warning",
  pending: "warning",
  awaiting_approval: "warning",
  processing: "neutral",
  accepted: "neutral",
  expired: "neutral",
  exceptions: "warning",
  blocked: "warning",
};
// Codes whose name on screen differs from the code itself. Every other code is only written out.
const labelMap: Record<string, string> = { provider_clearing: "Processor clearing" };

export function displayLabel(code: string): string {
  const words = code.replaceAll("_", " ");
  return labelMap[code] ?? words.charAt(0).toUpperCase() + words.slice(1);
}
export function StatusBadge({ status }: { status: string }) {
  const text = displayLabel(status);
  return (
    <span className={`status status-${toneMap[status.toLowerCase()] ?? "neutral"}`}>
      <span aria-hidden="true" className="status-dot" />
      {text}
    </span>
  );
}

export function Money({ minor, signed = false }: { minor: number | bigint; signed?: boolean }) {
  return <span className="money">{formatMoney(minor, { signed })}</span>;
}

export type Column<T> = {
  key: string;
  title: string;
  numeric?: boolean;
  render: (row: T) => ReactNode;
};
export function DataTable<T>({
  caption,
  columns,
  rows,
  loading,
  error,
  empty = "No records to show.",
}: {
  caption: string;
  columns: Column<T>[];
  rows: T[];
  loading?: boolean;
  error?: string;
  empty?: string;
}) {
  return (
    <section className="table-section" aria-label={caption}>
      {loading ? (
        <p className="table-feedback" role="status">
          Refreshing {caption.toLowerCase()}…
        </p>
      ) : error && rows.length ? (
        <p className="table-feedback error-text" role="alert">
          Refresh failed: {error}
        </p>
      ) : null}
      <div className="table-wrap">
        <table>
          <caption>{caption}</caption>
          <thead>
            <tr>
              {columns.map((column) => (
                <th key={column.key} className={column.numeric ? "numeric" : undefined} scope="col">
                  {column.title}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {error && rows.length === 0 ? (
              <tr>
                <td colSpan={columns.length}>{error}</td>
              </tr>
            ) : rows.length === 0 ? (
              <tr>
                <td colSpan={columns.length}>{loading ? "Loading records…" : empty}</td>
              </tr>
            ) : (
              rows.map((row, index) => (
                <tr key={index}>
                  {columns.map((column) => (
                    <td key={column.key} className={column.numeric ? "numeric" : undefined}>
                      {column.render(row)}
                    </td>
                  ))}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function Dialog({
  open,
  title,
  children,
  onClose,
}: {
  open: boolean;
  title: string;
  children: ReactNode;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const returnFocus = useRef<HTMLElement | null>(null);
  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      returnFocus.current =
        document.activeElement instanceof HTMLElement ? document.activeElement : null;
      dialog.showModal();
    }
    if (!open && dialog.open) dialog.close();
  }, [open]);
  return (
    <dialog
      ref={ref}
      aria-labelledby="dialog-title"
      onClose={() => {
        onClose();
        returnFocus.current?.focus();
      }}
    >
      <h2 id="dialog-title">{title}</h2>
      {children}
      <Button type="button" className="button-secondary dialog-close" onClick={onClose}>
        Close
      </Button>
    </dialog>
  );
}

export function ConfirmSummary({
  title,
  items,
}: {
  title: string;
  items: Array<{ label: string; value: ReactNode }>;
}) {
  return (
    <section className="confirm-summary" aria-label={title}>
      <h3>{title}</h3>
      <dl>
        {items.map((item) => (
          <div key={item.label}>
            <dt>{item.label}</dt>
            <dd>{item.value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

export function EmptyState({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="empty-state">
      <h2>{title}</h2>
      <p>{children}</p>
    </section>
  );
}

export function ErrorState({
  title = "Something went wrong",
  message,
  correlationId,
}: {
  title?: string;
  message: string;
  correlationId?: string;
}) {
  return (
    <section className="error-state" role="alert">
      <h2>{title}</h2>
      <p>{message}</p>
      {correlationId ? (
        <p>
          Reference: <code>{correlationId}</code>
        </p>
      ) : null}
    </section>
  );
}

export function DisabledReason({ reason }: { reason: string }) {
  return <span className="disabled-reason">{reason}</span>;
}

export function Timeline({
  events,
}: {
  events: Array<{ title: string; time: string; detail?: string; outcome?: string }>;
}) {
  return (
    <ol className="timeline">
      {events.map((event, index) => (
        <li key={`${event.title}-${index}`}>
          <span className="timeline-mark" aria-hidden="true" />
          <div>
            <h3>{event.title}</h3>
            <time dateTime={event.time}>{formatUtcDate(event.time, "UTC", true)}</time>
            {event.detail ? <p>{event.detail}</p> : null}
            {event.outcome && event.outcome !== "ok" ? (
              <span className="timeline-outcome">{displayLabel(event.outcome)}</span>
            ) : null}
          </div>
        </li>
      ))}
    </ol>
  );
}

export function KeyValueList({ items }: { items: Array<{ label: string; value: ReactNode }> }) {
  return (
    <dl className="key-values">
      {items.map((item) => (
        <div key={item.label}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Pagination({
  nextCursor,
  onNext,
  onPrevious,
  hasPrevious,
}: {
  nextCursor: string | null;
  onNext: (cursor: string) => void;
  onPrevious?: () => void;
  hasPrevious?: boolean;
}) {
  return (
    <div className="pagination">
      <Button
        type="button"
        className="button-secondary"
        disabled={!hasPrevious}
        onClick={onPrevious}
      >
        Previous page
      </Button>
      <span>{nextCursor ? "More records available" : "End of records"}</span>
      <Button type="button" disabled={!nextCursor} onClick={() => nextCursor && onNext(nextCursor)}>
        Next page
      </Button>
    </div>
  );
}

export function CopyableId({ value }: { value: string }) {
  const short = value.length > 20 ? `${value.slice(0, 9)}…${value.slice(-7)}` : value;
  return (
    <button
      type="button"
      className="copy-id"
      title={value}
      onClick={() => void navigator.clipboard.writeText(value)}
    >
      <code>{short}</code>
      <span aria-hidden="true">Copy</span>
    </button>
  );
}

export function ThemeToggle() {
  const [dark, setDark] = useState(false);
  useEffect(() => {
    const stored = localStorage.getItem("lf-theme");
    const enabled = stored
      ? stored === "dark"
      : window.matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.dataset.theme = enabled ? "dark" : "light";
    queueMicrotask(() => setDark(enabled));
  }, []);
  function toggle() {
    const next = !dark;
    document.documentElement.dataset.theme = next ? "dark" : "light";
    localStorage.setItem("lf-theme", next ? "dark" : "light");
    setDark(next);
  }
  return (
    <button
      type="button"
      className="theme-toggle"
      onClick={toggle}
      aria-label={`Use ${dark ? "light" : "dark"} theme; switch to ${dark ? "light" : "dark"} theme`}
    >
      <span>{dark ? "Use light theme" : "Use dark theme"}</span>
    </button>
  );
}

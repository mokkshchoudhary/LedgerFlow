"use client";

import Link from "next/link";
import { DashboardHref, UtcTime } from "@/components/dashboard";
import { StatusBadge } from "@/components/ui";
import type { DemoStep } from "@/lib/api-types";

// A check of a step that has not run yet is not a mismatch.
const finished = new Set<DemoStep["status"]>(["passed", "failed"]);

export function DemoStepView({ step, merchantId }: { step: DemoStep; merchantId: string }) {
  return (
    <section className="run-step" aria-labelledby={`demo-step-${step.number}`}>
      <h3 id={`demo-step-${step.number}`}>
        Step {step.number}: {step.title} <StatusBadge status={step.status} />
      </h3>
      <p>{step.why}</p>
      {step.checks.length ? (
        <div className="table-wrap">
          <table className="demo-checks">
            <caption className="sr-only">Step {step.number} checks</caption>
            <thead>
              <tr>
                <th scope="col">Check</th>
                <th scope="col">Expected</th>
                <th scope="col">Actual</th>
              </tr>
            </thead>
            <tbody>
              {step.checks.map((check, index) => {
                const outcome = check.ok
                  ? "passed"
                  : finished.has(step.status)
                    ? "mismatch"
                    : "not checked yet";
                return (
                  <tr
                    className={outcome === "mismatch" ? "error-text" : ""}
                    key={`${check.name}-${index}`}
                  >
                    <th scope="row">
                      {check.name} · {outcome}
                    </th>
                    <td>{check.expected}</td>
                    <td>{outcome === "not checked yet" ? "—" : check.actual}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <p>No checks have been reported for this step yet.</p>
      )}
      {step.events.length ? (
        <ol className="history-list" aria-label={`Step ${step.number} events`}>
          {step.events.map((event, index) => (
            <li key={`${event.at}-${index}`}>
              <strong>{event.title}</strong> · <UtcTime value={event.at} />
              {event.detail ? <p>{event.detail}</p> : null}
            </li>
          ))}
        </ol>
      ) : null}
      {step.evidence.length ? (
        <ul className="evidence-list">
          {step.evidence.map((item) => {
            const href = DashboardHref({ merchantId, href: item.href });
            return (
              <li key={`${item.label}-${item.href}`}>
                {href ? (
                  <Link className="text-link" href={href}>
                    {item.label}
                  </Link>
                ) : (
                  <span>{item.label}</span>
                )}
              </li>
            );
          })}
        </ul>
      ) : null}
    </section>
  );
}

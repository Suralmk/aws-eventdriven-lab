import type { ButtonHTMLAttributes, InputHTMLAttributes, ReactNode } from "react";
import type { OrderStatus, Result } from "../api";

export function Field({ label, hint, ...input }: { label: string; hint?: ReactNode } & InputHTMLAttributes<HTMLInputElement>) {
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      <input className="input" spellCheck={false} autoComplete="off" {...input} />
      {hint && <span className="field-hint">{hint}</span>}
    </label>
  );
}

export function Button({ variant = "quiet", busy, children, ...rest }: { variant?: "primary" | "quiet" | "danger"; busy?: boolean } & ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button className={`btn btn-${variant}`} aria-busy={busy || undefined} disabled={busy || rest.disabled} {...rest}>
      {children}
    </button>
  );
}

export function StatusPill({ status }: { status: OrderStatus | string }) {
  return <span className={`status status-${status}`}>{status}</span>;
}

/** One line under a form: what the API answered to the last submit. */
export function Outcome({ result, success }: { result: Result<unknown> | null; success: ReactNode }) {
  if (!result) return null;
  return (
    <p className={`outcome ${result.ok ? "is-ok" : "is-error"}`} role="status">
      <span className="mono">{result.status ?? "ERR"}</span>
      {result.ok ? success : result.error}
    </p>
  );
}

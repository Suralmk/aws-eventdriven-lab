import { useCallback, useEffect, useState } from "react";
import { API_KEY, BASE_URL, call, type Health as HealthBody, type Ready, type Result } from "../api";
import { Button, Outcome } from "./ui";

export function Health() {
  const [health, setHealth] = useState<Result<HealthBody> | null>(null);
  const [ready, setReady] = useState<Result<Ready> | null>(null);
  const [busy, setBusy] = useState(false);

  const run = useCallback(async () => {
    setBusy(true);
    const [h, r] = await Promise.all([call<HealthBody>("GET", "/health"), call<Ready>("GET", "/ready")]);
    setHealth(h);
    setReady(r);
    setBusy(false);
  }, []);

  useEffect(() => {
    run();
  }, [run]);

  // /ready answers 503 with the same body when a check fails.
  const checks = (ready?.body as Ready | null)?.checks ?? null;

  return (
    <section className="block" aria-labelledby="health">
      <div className="block-head">
        <h2 id="health">Health</h2>
        <Button onClick={run} busy={busy}>
          Check again
        </Button>
      </div>

      <dl className="facts">
        <dt>Base URL</dt>
        <dd className="mono">{BASE_URL}</dd>
        <dt>API key</dt>
        <dd>{API_KEY ? <span className="mono">set, ends in {API_KEY.slice(-4)}</span> : <span className="tone-warn">not set (VITE_API_KEY). Order and payment calls will get 401.</span>}</dd>
        <dt>
          <code>GET /health</code>
        </dt>
        <dd>{health ? health.ok && health.data ? `${health.data.status}, ${health.data.name} ${health.data.version}, env ${health.data.env}` : <Outcome result={health} success={null} /> : "…"}</dd>
        <dt>
          <code>GET /ready</code>
        </dt>
        <dd>
          {!ready ? (
            "…"
          ) : checks ? (
            <ul className="checks">
              {Object.entries(checks).map(([name, value]) => (
                <li key={name}>
                  <span className={`dot ${value === "ok" ? "dot-ok" : "dot-bad"}`} aria-hidden />
                  <span className="mono">{name}</span>
                  <span className={value === "ok" ? "muted" : "tone-bad"}>{value}</span>
                </li>
              ))}
            </ul>
          ) : (
            <Outcome result={ready} success={null} />
          )}
        </dd>
      </dl>
    </section>
  );
}

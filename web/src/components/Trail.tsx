import { useState } from "react";
import { clearTrail, useTrail, type Entry } from "../api";

function tone(status: number | null) {
  if (status === null || status >= 500) return "bad";
  if (status >= 400) return "warn";
  return "ok";
}

const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });

function Row({ entry }: { entry: Entry }) {
  const [open, setOpen] = useState(false);
  return (
    <li className="trail-row" data-open={open || undefined}>
      <button className="trail-line" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="trail-method">{entry.method}</span>
        <span className="trail-path">{entry.path}</span>
        <span className={`trail-code tone-${tone(entry.status)}`}>{entry.status ?? "ERR"}</span>
        <span className="trail-ms">{entry.ms} ms</span>
      </button>
      {open && (
        <div className="trail-body">
          <p className="trail-at">{time.format(entry.at)}</p>
          {entry.request !== undefined && (
            <>
              <p className="trail-label">Request</p>
              <pre>{JSON.stringify(entry.request, null, 2)}</pre>
            </>
          )}
          <p className="trail-label">Response</p>
          <pre>{JSON.stringify(entry.response, null, 2)}</pre>
        </div>
      )}
    </li>
  );
}

/** Narrow screens: the trail sits below the forms, so the newest request also shows under the tabs. */
export function LatestRequest() {
  const [last] = useTrail();
  if (!last) return null;
  return (
    <a className="latest" href="#requests" key={last.id}>
      <span className="trail-method">{last.method}</span>
      <span className="trail-path">{last.path}</span>
      <span className={`trail-code tone-${tone(last.status)}`}>{last.status ?? "ERR"}</span>
      <span className="trail-ms">{last.ms} ms</span>
    </a>
  );
}

export function Trail() {
  const entries = useTrail();
  return (
    <aside className="trail" id="requests" aria-label="Requests">
      <div className="trail-head">
        <h2>Requests</h2>
        {entries.length > 0 && (
          <button className="link" onClick={clearTrail}>
            Clear
          </button>
        )}
      </div>
      {entries.length === 0 ? (
        <p className="empty">Every call you make shows up here with its status code and response.</p>
      ) : (
        <ol className="trail-list">
          {entries.map((e) => (
            <Row key={e.id} entry={e} />
          ))}
        </ol>
      )}
    </aside>
  );
}

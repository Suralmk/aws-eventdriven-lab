import { useEffect, useState } from "react";
import { API_KEY, BASE_URL, call, type Health as HealthBody } from "./api";
import { Health } from "./components/Health";
import { Orders, type PayDraft } from "./components/Orders";
import { Payments } from "./components/Payments";
import { Tabs } from "./components/Tabs";
import { LatestRequest, Trail } from "./components/Trail";

const TABS = [
  { id: "orders", label: "Orders" },
  { id: "payments", label: "Payments" },
  { id: "health", label: "Health" },
] as const;

type TabId = (typeof TABS)[number]["id"];

/** Header indicator: polls /health quietly (not logged in the trail). */
function useLiveness() {
  const [state, setState] = useState<{ up: boolean | null; label: string }>({ up: null, label: "checking" });
  useEffect(() => {
    let alive = true;
    async function ping() {
      const res = await call<HealthBody>("GET", "/health", undefined, { quiet: true });
      if (!alive) return;
      setState(res.ok && res.data ? { up: true, label: `up · v${res.data.version} · ${res.data.env}` } : { up: false, label: res.status ? `down · ${res.status}` : "unreachable" });
    }
    ping();
    const timer = setInterval(ping, 30_000);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, []);
  return state;
}

export default function App() {
  const [tab, setTab] = useState<TabId>("orders");
  const [payDraft, setPayDraft] = useState<PayDraft | null>(null);
  const live = useLiveness();

  function pay(draft: PayDraft) {
    setPayDraft(draft);
    setTab("payments");
  }

  return (
    <div className="page">
      <header className="top">
        <p className="brand">
          eventdriven <span>console</span>
        </p>
        <div className="top-meta">
          <span className="host mono" title="VITE_API_BASE_URL">
            {BASE_URL.replace(/^https?:\/\//, "")}
          </span>
          <span className="live">
            <span className={`dot ${live.up === null ? "" : live.up ? "dot-ok" : "dot-bad"}`} aria-hidden />
            {live.label}
          </span>
          {API_KEY ? <span className="mono">key …{API_KEY.slice(-4)}</span> : <span className="tone-warn">no API key</span>}
        </div>
      </header>

      <Tabs tabs={TABS} value={tab} onChange={setTab} />
      <LatestRequest />

      <div className="work">
        <main id={`panel-${tab}`} role="tabpanel" aria-labelledby={`tab-${tab}`} className="panel">
          {tab === "orders" && <Orders onPay={pay} />}
          {tab === "payments" && <Payments draft={payDraft} />}
          {tab === "health" && <Health />}
        </main>
        <Trail />
      </div>
    </div>
  );
}
